#!/usr/bin/env python3
"""Authenticate one failed production deploy as a baseline-input source only."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
import re
import stat
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Mapping

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from platform_backup_success_guard import (  # noqa: E402
    BackupBinding, BackupProofError, GitHubBackupProofApi, validate_receipt_archive,
)
from platform_live_qa_sequence import validate_actual_deploy_receipt  # noqa: E402
from platform_candidate_acceptance_receipt import ReceiptError, validate_receipt as validate_candidate_receipt  # noqa: E402
from platform_production_classifier_artifact import validate_manifest  # noqa: E402
from platform_workflow_provenance import (  # noqa: E402
    validate_autodeploy_dispatch, validate_failed_report_deployment,
    validate_recovery_source_security_gates,
)
from platform_workflow_input_guard import (  # noqa: E402
    validate_deployment_payload, validate_host_tools_payload,
)

REPOSITORY = "StrayForest/old_sparky"
DEPLOY_WORKFLOW_PATH = ".github/workflows/platform-production-deploy.yml"
DEPLOY_WORKFLOW_ID = 339062690
INCIDENT_SOURCE_SHA = "3d318f1f52e6f8b8bc0134d33690259881d620fe"
INCIDENT_DEPLOY_RUN_ID = "50394990144"
INCIDENT_DEPLOY_ATTEMPT = "1"
INCIDENT_RELEASE_SLUG = "gha-50394990144-1-3d318f1f52e6"
INCIDENT_FAILED_JOB_ID = 155487104352
INCIDENT_FAILED_JOB_NAME = "Deploy production"
INCIDENT_FAILED_STEP = "Validate actual-deployment handoff outputs"

SECURITY_RUN_ID = "50392475877"
SECURITY_RUN_ATTEMPT = "1"
SECURITY_WORKFLOW_ID = 339062797
SECURITY_ROUTE_ARTIFACT_ID = 17269302277
SECURITY_ROUTE_ARTIFACT_DIGEST = "sha256:092f1719371a0a46544c86222567b54fa02b1d8fb3ec7c1c0f6add6a32023ab0"
AUTO_RUN_ID = "50394378082"
AUTO_RUN_ATTEMPT = "1"
BACKUP_RUN_ID = "50394432119"
BACKUP_RUN_ATTEMPT = "1"
BACKUP_WORKFLOW_ID = 347174950
BACKUP_JOB_ID = 155480631209
BACKUP_ARTIFACT_ID = 17270630933
BACKUP_ARTIFACT_DIGEST = "sha256:96ed83463afa579bb813a31de26ab68b14ab8a1e47eb267b2a38fcc1bbe0ad43"

DEPLOY_INPUT_ARTIFACT_ID = 17270401821
DEPLOY_INPUT_ARTIFACT_DIGEST = "sha256:4ab4389e59e5abf39df4aa07af74d52b601f4c1ec071c34ec52ed6781e6a91b7"
HOST_TOOLS_HANDOFF_ARTIFACT_ID = 17270687205
HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST = "sha256:b4c880a7b374689928e8ec0bc203e465d93d0c85854044ae0bc0a9c98c00eb03"
HOST_TOOLS_BUNDLE_ARTIFACT_ID = 17270341242
RELEASE_ARTIFACT_ID = 17269113588
RELEASE_ARTIFACT_DIGEST = "sha256:9a27caf9d4f90e19ab2591764bf5eaee439278cd3932030eedf9210213b31f1b"
ACTUAL_RECEIPT_ARTIFACT_ID = 17271470680
ACTUAL_RECEIPT_ARTIFACT_DIGEST = "sha256:8f40fa5ff1c8a9f0947c254e81cbbb727312a40ea67f3cbe1126e7eac0f005ee"
HOST_TOOLS_SHA = "5bb288d96229b04415ebce99ecc2f91b137e5fb8"

# A second, separate baseline-input attribution is pinned to the recovered
# f39 deployment. Keep it independent from the 3d report-only case above: this
# run failed during the remote deployment step, and its actual-deployment
# success receipt and post-deploy QA were never produced.
F39_SOURCE_SHA = "f39fc992c2b7279b4debf162111f9e2db16dad27"
F39_DEPLOY_RUN_ID = "50444038280"
F39_DEPLOY_ATTEMPT = "1"
F39_RELEASE_SLUG = "gha-50444038280-1-f39fc992c2b7"
F39_FAILED_JOB_ID = 155649688829
F39_FAILED_JOB_NAME = "Deploy production"
F39_FAILED_STEP = "Run production preflight or deployment"
F39_SECURITY_RUN_ID = "50442532009"
F39_SECURITY_RUN_ATTEMPT = "1"
F39_SECURITY_ROUTE_ARTIFACT_ID = 17291073232
F39_SECURITY_ROUTE_ARTIFACT_DIGEST = "sha256:26d8381fc631b37bf433129ec2e6d0b00b7395bce91296bde1597b25853465d2"
F39_SECURITY_RUNTIME_ARTIFACT_ID = 17290724933
F39_SECURITY_RUNTIME_ARTIFACT_DIGEST = "sha256:9810072790c594a0aac54c1a4e35eb3e20e2e3677e63c09cbe2b0f4f40ee8e1d"
F39_AUTO_RUN_ID = "50443609126"
F39_AUTO_RUN_ATTEMPT = "1"
F39_BACKUP_RUN_ID = "50443646828"
F39_BACKUP_RUN_ATTEMPT = "1"
F39_BACKUP_JOB_ID = 155645578979
F39_BACKUP_ARTIFACT_ID = 17291343438
F39_BACKUP_ARTIFACT_DIGEST = "sha256:e09f26d9c7d39fdef81f88c8d9846b440b5e2b8ea34d28474f4216d6c81dffd5"
F39_RELEASE_ARTIFACT_ID = 17292002078
F39_RELEASE_ARTIFACT_DIGEST = "sha256:4513a2bef1959d442c10dfa91c7d87107adfd9f9cfbe310bbcba97309db1fb5f"
F39_TARGET_ACCEPTANCE_ARTIFACT_ID = 17291794008
F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST = "sha256:1cd22bdf5802ad46f11943e361f54794e1df8a4eb2bfc566d32a1df813d2038f"
F39_BASELINE_ACCEPTANCE_ARTIFACT_ID = 17292097744
F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST = "sha256:2a174116ee8afa3e32409cc0b12881c08ce9476f8b63f5c911567a3bd56107ae"
F39_CANDIDATE_HANDOFF_ARTIFACT_ID = 17291638634
F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST = "sha256:5fc47ce4ed4549ce710457e707f253334fa709afc118d750ed3f48d61a534100"
F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID = 17292250779
F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST = "sha256:766f80e6afb4c611df831a1d4754068f32ec4a27bc296af7dbffe456b55a34ff"
F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID = 17291657864
F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST = "sha256:87f7ab524650c23998777c26da821d8b79f124a0b4e9a421b8743ad18376741c"
F39_PREVIOUS_SOURCE_SHA = "9ba1ff0dd89f4bcd3dc12f8899d7b6b56f55bc25"
F39_PREVIOUS_RELEASE_SLUG = "gha-50434620524-1-9ba1ff0dd89f"
F39_PREVIOUS_DEPLOY_RUN_ID = "50434620524"
F39_PREVIOUS_RELEASE_ARTIFACT_ID = 17287053766
F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST = "sha256:f5fb19a4c3f3644d036ee69aa6ae7494ef909f4fadf8a94e6853fc8d340f12ce"
F39_PREVIOUS_RELEASE_ARTIFACT_SIZE = 74_380_194
F39_DEPLOY_INPUT_ARTIFACT_ID = 17291927065
F39_DEPLOY_INPUT_ARTIFACT_DIGEST = "sha256:bf5fe3d8b58fc37a0ddbfd4d80255324ab75ba81ea232bddb1dfdaf1c743e5b2"
F39_DEPLOY_INPUT_ARTIFACT_SIZE = 419
F39_RELEASE_ARTIFACT_SIZE = 74_381_106
F39_TARGET_ACCEPTANCE_ARTIFACT_SIZE = 1_022
F39_BASELINE_ACCEPTANCE_ARTIFACT_SIZE = 1_848
F39_CANDIDATE_HANDOFF_ARTIFACT_SIZE = 148_817_678
F39_HOST_TOOLS_HANDOFF_ARTIFACT_SIZE = 743
F39_HOST_TOOLS_BUNDLE_ARTIFACT_SIZE = 507_466
F39_BACKUP_ARTIFACT_SIZE = 986
F39_SECURITY_ROUTE_ARTIFACT_SIZE = 624
F39_SECURITY_RUNTIME_ARTIFACT_SIZE = 2_389

MAX_PROOF_BYTES = 32_768
MAX_SMALL_ARTIFACT_BYTES = 1_048_576
MAX_RELEASE_ARTIFACT_BYTES = 100_000_000
PROOF_KIND = "platform-incident-active-baseline-input"
PROOF_PURPOSE = "baseline_artifact_authentication_only"
PROOF_MEMBER = "incident-baseline-input.json"
F39_PROOF_KIND = "platform-incident-active-baseline-f39-input"
F39_PROOF_MEMBER = "f39-baseline-input.json"

CONSUMER_KEYS = frozenset({
    "target_sha", "deploy_run_id", "deploy_run_attempt", "security_run_id",
    "security_run_attempt", "autodeploy_run_id", "autodeploy_run_attempt",
})
INCIDENT_KEYS = frozenset({
    "source_sha", "release_slug", "deploy_run_id", "deploy_run_attempt",
    "failed_job_id", "failed_step", "security_run_id", "security_run_attempt",
    "classifier_manifest_digest", "backup_run_id", "backup_run_attempt",
    "backup_artifact_id", "backup_artifact_digest", "backup_receipt_sha256",
    "autodeploy_run_id", "autodeploy_run_attempt", "release_artifact_id",
    "release_artifact_digest", "release_archive_sha256", "release_json_sha256",
    "actual_receipt_artifact_id", "actual_receipt_artifact_digest",
    "actual_receipt_sha256", "host_tools_sha", "host_tools_handoff_artifact_id",
    "host_tools_handoff_artifact_digest", "host_readonly_output_sha256",
})
PROOF_KEYS = frozenset({"schema", "kind", "purpose", "consumer", "incident"})
F39_INCIDENT_KEYS = frozenset({
    "source_sha", "release_slug", "deploy_run_id", "deploy_run_attempt",
    "failed_job_id", "failed_step", "security_run_id", "security_run_attempt",
    "classifier_artifact_id", "classifier_artifact_digest", "classifier_manifest_digest",
    "security_runtime_artifact_id", "security_runtime_artifact_digest",
    "deploy_input_artifact_id", "deploy_input_artifact_digest",
    "backup_run_id", "backup_run_attempt",
    "backup_artifact_id", "backup_artifact_digest", "backup_receipt_sha256",
    "autodeploy_run_id", "autodeploy_run_attempt", "release_artifact_id",
    "release_artifact_digest", "release_archive_sha256", "release_json_sha256",
    "target_acceptance_artifact_id", "target_acceptance_artifact_digest",
    "baseline_acceptance_artifact_id", "baseline_acceptance_artifact_digest",
    "candidate_handoff_artifact_id", "candidate_handoff_artifact_digest",
    "actual_deployment_receipt_absent", "host_tools_sha",
    "host_tools_handoff_artifact_id", "host_tools_handoff_artifact_digest",
    "host_tools_bundle_artifact_id", "host_tools_bundle_artifact_digest",
    "previous_source_sha", "previous_release_slug", "baseline_release_json_sha256",
    "previous_release_artifact_id", "previous_release_artifact_digest",
    "baseline_archive_sha256", "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
    "candidate_receipt_sha256", "candidate_unit_config_sha256",
    "opened_receipt_sha256", "host_proof_sha256",
    "host_readonly_output_sha256",
})
HOST_PROOF_KEYS = frozenset({
    "schema", "status", "source_sha", "release_slug", "release_json_sha256",
    "archive_sha256", "candidate_receipt_sha256", "candidate_unit_config_sha256",
    "baseline_source_sha", "baseline_release_slug", "baseline_release_json_sha256",
    "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
    "workflow_run_id", "workflow_run_attempt", "classifier_run_id",
    "classifier_run_attempt", "operation_id", "opened_receipt_sha256",
    "host_proof_sha256", "transaction_pending", "systemd_runtime_policy_validated",
    "http_health_validated", "write_performed", "workflow_conclusion_attested",
})

_ID_RE = re.compile(r"[1-9][0-9]{0,19}\Z")
_ATTEMPT_RE = re.compile(r"[1-9][0-9]{0,5}\Z")
_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
_HEX_RE = re.compile(r"[0-9a-f]{64}\Z")


class IncidentBaselineError(ValueError):
    """The exact incident attribution is absent, stale, or malformed."""


def _api_sha256_digest(value: object) -> str:
    """Normalize the two closed GitHub artifact-digest presentations."""

    if not isinstance(value, str):
        raise IncidentBaselineError("artifact_digest_invalid")
    raw = value.removeprefix("sha256:")
    if _HEX_RE.fullmatch(raw) is None or value not in {raw, f"sha256:{raw}"}:
        raise IncidentBaselineError("artifact_digest_invalid")
    return f"sha256:{raw}"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise IncidentBaselineError("duplicate_json_key")
        result[key] = value
    return result


def _canonical(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return (text + "\n").encode("ascii")


def _read_closed_json(path: Path, *, max_bytes: int) -> tuple[dict[str, Any], bytes]:
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or path.is_symlink() or info.st_uid != os.getuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077
                or not 1 <= info.st_size <= max_bytes):
            raise IncidentBaselineError("input_file_identity_invalid")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino, opened.st_size) != (info.st_dev, info.st_ino, info.st_size):
                raise IncidentBaselineError("input_file_changed")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                raw = stream.read(max_bytes + 1)
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if (len(raw) != info.st_size or len(raw) > max_bytes
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)):
            raise IncidentBaselineError("input_file_changed")
        value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_object)
    except IncidentBaselineError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        raise IncidentBaselineError("input_json_invalid") from None
    if not isinstance(value, dict):
        raise IncidentBaselineError("input_json_invalid")
    return value, raw


def validate_host_readonly_proof(value: object, *, host_tools_sha: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != HOST_PROOF_KEYS:
        raise IncidentBaselineError("host_proof_schema_invalid")
    fixed = {
        "status": "opened_release_verified", "source_sha": INCIDENT_SOURCE_SHA,
        "release_slug": INCIDENT_RELEASE_SLUG, "workflow_run_id": INCIDENT_DEPLOY_RUN_ID,
        "workflow_run_attempt": INCIDENT_DEPLOY_ATTEMPT, "classifier_run_id": SECURITY_RUN_ID,
        "classifier_run_attempt": SECURITY_RUN_ATTEMPT,
    }
    if type(value.get("schema")) is not int or value["schema"] != 1:
        raise IncidentBaselineError("host_proof_schema_invalid")
    if any(value.get(key) != expected for key, expected in fixed.items()):
        raise IncidentBaselineError("host_proof_binding_invalid")
    for field in ("transaction_pending", "write_performed", "workflow_conclusion_attested"):
        if type(value.get(field)) is not bool or value[field] is not False:
            raise IncidentBaselineError("host_proof_mutation_or_pending")
    for field in ("systemd_runtime_policy_validated", "http_health_validated"):
        if type(value.get(field)) is not bool or value[field] is not True:
            raise IncidentBaselineError("host_proof_health_invalid")
    for field in ("release_json_sha256", "archive_sha256", "candidate_receipt_sha256",
                  "candidate_unit_config_sha256", "baseline_release_json_sha256",
                  "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
                  "opened_receipt_sha256", "host_proof_sha256"):
        if not isinstance(value.get(field), str) or _HEX_RE.fullmatch(value[field]) is None:
            raise IncidentBaselineError("host_proof_digest_invalid")
    baseline_sha = value.get("baseline_source_sha")
    baseline_slug = value.get("baseline_release_slug")
    if (_SHA_RE.fullmatch(baseline_sha) is None or not isinstance(baseline_slug, str)
            or re.fullmatch(r"gha-[1-9][0-9]{0,19}-[1-9][0-9]{0,5}-[0-9a-f]{12}", baseline_slug) is None
            or not baseline_slug.endswith(f"-{baseline_sha[:12]}")):
        raise IncidentBaselineError("host_proof_previous_identity_invalid")
    if (not isinstance(value.get("operation_id"), str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value["operation_id"])):
        raise IncidentBaselineError("host_proof_operation_invalid")
    if host_tools_sha != HOST_TOOLS_SHA:
        raise IncidentBaselineError("host_tools_generation_invalid")
    return dict(value)


def validate_active_baseline(value: object, host: Mapping[str, Any]) -> None:
    keys = {"schema", "source_sha", "release_slug", "release_json_sha256",
            "current_link_dev", "current_link_ino", "release_dev", "release_ino", "pending_operation"}
    if (not isinstance(value, dict) or set(value) != keys
            or type(value.get("schema")) is not int or value.get("schema") != 1
            or value.get("source_sha") != INCIDENT_SOURCE_SHA
            or value.get("release_slug") != INCIDENT_RELEASE_SLUG
            or value.get("release_json_sha256") != host.get("release_json_sha256")
            or type(value.get("pending_operation")) is not bool or value["pending_operation"]
            or any(type(value.get(key)) is not int or value[key] < 0 for key in ("current_link_dev", "release_dev"))
            or any(type(value.get(key)) is not int or value[key] <= 0 for key in ("current_link_ino", "release_ino"))):
        raise IncidentBaselineError("active_baseline_identity_invalid")


def validate_f39_host_readonly_proof(value: object, *, host_tools_sha: str) -> dict[str, Any]:
    """Validate the fresh host-only proof for the recovered f39 release."""

    if not isinstance(value, dict) or set(value) != HOST_PROOF_KEYS:
        raise IncidentBaselineError("f39_host_proof_schema_invalid")
    fixed = {
        "status": "opened_release_verified", "source_sha": F39_SOURCE_SHA,
        "release_slug": F39_RELEASE_SLUG, "workflow_run_id": F39_DEPLOY_RUN_ID,
        "workflow_run_attempt": F39_DEPLOY_ATTEMPT,
        "classifier_run_id": F39_SECURITY_RUN_ID,
        "classifier_run_attempt": F39_SECURITY_RUN_ATTEMPT,
        "baseline_source_sha": F39_PREVIOUS_SOURCE_SHA,
        "baseline_release_slug": F39_PREVIOUS_RELEASE_SLUG,
    }
    if type(value.get("schema")) is not int or value["schema"] != 1:
        raise IncidentBaselineError("f39_host_proof_schema_invalid")
    if any(value.get(key) != expected for key, expected in fixed.items()):
        raise IncidentBaselineError("f39_host_proof_binding_invalid")
    for field in ("transaction_pending", "write_performed", "workflow_conclusion_attested"):
        if type(value.get(field)) is not bool or value[field] is not False:
            raise IncidentBaselineError("f39_host_proof_mutation_or_pending")
    for field in ("systemd_runtime_policy_validated", "http_health_validated"):
        if type(value.get(field)) is not bool or value[field] is not True:
            raise IncidentBaselineError("f39_host_proof_health_invalid")
    for field in ("release_json_sha256", "archive_sha256", "candidate_receipt_sha256",
                  "candidate_unit_config_sha256", "baseline_release_json_sha256",
                  "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
                  "opened_receipt_sha256", "host_proof_sha256"):
        if not isinstance(value.get(field), str) or _HEX_RE.fullmatch(value[field]) is None:
            raise IncidentBaselineError("f39_host_proof_digest_invalid")
    if (not isinstance(value.get("operation_id"), str)
            or re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value["operation_id"]) is None):
        raise IncidentBaselineError("f39_host_proof_operation_invalid")
    if host_tools_sha != HOST_TOOLS_SHA:
        raise IncidentBaselineError("host_tools_generation_invalid")
    return dict(value)


def validate_f39_active_baseline(value: object, host: Mapping[str, Any]) -> None:
    keys = {"schema", "source_sha", "release_slug", "release_json_sha256",
            "current_link_dev", "current_link_ino", "release_dev", "release_ino", "pending_operation"}
    if (not isinstance(value, dict) or set(value) != keys
            or type(value.get("schema")) is not int or value.get("schema") != 1
            or value.get("source_sha") != F39_SOURCE_SHA
            or value.get("release_slug") != F39_RELEASE_SLUG
            or value.get("release_json_sha256") != host.get("release_json_sha256")
            or type(value.get("pending_operation")) is not bool or value["pending_operation"]
            or any(type(value.get(key)) is not int or value[key] < 0 for key in ("current_link_dev", "release_dev"))
            or any(type(value.get(key)) is not int or value[key] <= 0 for key in ("current_link_ino", "release_ino"))):
        raise IncidentBaselineError("f39_active_baseline_identity_invalid")


def validate_consumer_binding(args: argparse.Namespace, env: Mapping[str, str]) -> dict[str, str]:
    values = {
        "target_sha": args.consumer_target_sha, "deploy_run_id": args.consumer_run_id,
        "deploy_run_attempt": args.consumer_run_attempt,
        "security_run_id": args.consumer_security_run_id,
        "security_run_attempt": args.consumer_security_run_attempt,
        "autodeploy_run_id": args.consumer_autodeploy_run_id,
        "autodeploy_run_attempt": args.consumer_autodeploy_run_attempt,
    }
    if (_SHA_RE.fullmatch(values["target_sha"]) is None or values["target_sha"] != env.get("GITHUB_SHA")
            or values["target_sha"] != env.get("TARGET_SHA")
            or values["deploy_run_id"] != env.get("GITHUB_RUN_ID")
            or values["deploy_run_attempt"] != env.get("GITHUB_RUN_ATTEMPT")
            or values["security_run_id"] != env.get("SECURITY_RUN_ID")
            or values["security_run_attempt"] != env.get("SECURITY_RUN_ATTEMPT")
            or values["autodeploy_run_id"] != env.get("AUTODEPLOY_RUN_ID")
            or values["autodeploy_run_attempt"] != env.get("AUTODEPLOY_RUN_ATTEMPT")):
        raise IncidentBaselineError("consumer_binding_invalid")
    for key in ("deploy_run_id", "security_run_id", "autodeploy_run_id"):
        if _ID_RE.fullmatch(values[key]) is None:
            raise IncidentBaselineError("consumer_binding_invalid")
    for key in ("deploy_run_attempt", "security_run_attempt", "autodeploy_run_attempt"):
        if _ATTEMPT_RE.fullmatch(values[key]) is None:
            raise IncidentBaselineError("consumer_binding_invalid")
    if (env.get("GITHUB_REPOSITORY") != REPOSITORY or env.get("GITHUB_REF") != "refs/heads/dev"
            or env.get("WORKFLOW_MODE") != "deploy"):
        raise IncidentBaselineError("consumer_context_invalid")
    return values


def validate_f39_consumer_binding(args: argparse.Namespace, env: Mapping[str, str]) -> dict[str, str]:
    # The incident source remains fixed at f39, while the proof is consumed by
    # the exact current reviewed dev deploy attempt. Bind the consumer to its
    # own SHA/run tuple without requiring that new source to equal the incident.
    return validate_consumer_binding(args, env)


def build_proof(consumer: Mapping[str, str], incident: Mapping[str, str]) -> dict[str, Any]:
    if set(consumer) != CONSUMER_KEYS or set(incident) != INCIDENT_KEYS:
        raise IncidentBaselineError("proof_fields_invalid")
    return {"schema": 1, "kind": PROOF_KIND, "purpose": PROOF_PURPOSE,
            "consumer": dict(consumer), "incident": dict(incident)}


def build_f39_proof(consumer: Mapping[str, str], incident: Mapping[str, str]) -> dict[str, Any]:
    if set(consumer) != CONSUMER_KEYS or set(incident) != F39_INCIDENT_KEYS:
        raise IncidentBaselineError("f39_proof_fields_invalid")
    return {"schema": 1, "kind": F39_PROOF_KIND, "purpose": PROOF_PURPOSE,
            "consumer": dict(consumer), "incident": dict(incident)}


def validate_proof(value: object, consumer: Mapping[str, str]) -> dict[str, Any]:
    if (not isinstance(value, dict) or set(value) != PROOF_KEYS
            or type(value.get("schema")) is not int or value.get("schema") != 1
            or value.get("kind") != PROOF_KIND or value.get("purpose") != PROOF_PURPOSE
            or value.get("consumer") != dict(consumer) or not isinstance(value.get("incident"), dict)
            or set(value["incident"]) != INCIDENT_KEYS):
        raise IncidentBaselineError("proof_binding_invalid")
    row = value["incident"]
    fixed = {
        "source_sha": INCIDENT_SOURCE_SHA, "release_slug": INCIDENT_RELEASE_SLUG,
        "deploy_run_id": INCIDENT_DEPLOY_RUN_ID, "deploy_run_attempt": INCIDENT_DEPLOY_ATTEMPT,
        "failed_job_id": str(INCIDENT_FAILED_JOB_ID), "failed_step": INCIDENT_FAILED_STEP,
        "security_run_id": SECURITY_RUN_ID, "security_run_attempt": SECURITY_RUN_ATTEMPT,
        "backup_run_id": BACKUP_RUN_ID, "backup_run_attempt": BACKUP_RUN_ATTEMPT,
        "backup_artifact_id": str(BACKUP_ARTIFACT_ID),
        "backup_artifact_digest": BACKUP_ARTIFACT_DIGEST,
        "autodeploy_run_id": AUTO_RUN_ID, "autodeploy_run_attempt": AUTO_RUN_ATTEMPT,
        "release_artifact_id": str(RELEASE_ARTIFACT_ID), "release_artifact_digest": RELEASE_ARTIFACT_DIGEST,
        "actual_receipt_artifact_id": str(ACTUAL_RECEIPT_ARTIFACT_ID),
        "actual_receipt_artifact_digest": ACTUAL_RECEIPT_ARTIFACT_DIGEST,
        "host_tools_sha": HOST_TOOLS_SHA,
        "host_tools_handoff_artifact_id": str(HOST_TOOLS_HANDOFF_ARTIFACT_ID),
        "host_tools_handoff_artifact_digest": HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
    }
    if any(row.get(key) != expected for key, expected in fixed.items()):
        raise IncidentBaselineError("proof_incident_mismatch")
    for key in INCIDENT_KEYS:
        if not isinstance(row.get(key), str) or not row[key] or len(row[key]) > 512:
            raise IncidentBaselineError("proof_incident_value_invalid")
    for key in ("classifier_manifest_digest", "backup_receipt_sha256", "release_archive_sha256",
                "release_json_sha256", "actual_receipt_sha256", "host_readonly_output_sha256"):
        if _HEX_RE.fullmatch(row[key]) is None:
            raise IncidentBaselineError("proof_incident_digest_invalid")
    for key in ("backup_artifact_id", "host_tools_handoff_artifact_id"):
        if _ID_RE.fullmatch(row[key]) is None:
            raise IncidentBaselineError("proof_incident_id_invalid")
    return value


def validate_f39_proof(value: object, consumer: Mapping[str, str]) -> dict[str, Any]:
    if (not isinstance(value, dict) or set(value) != PROOF_KEYS
            or type(value.get("schema")) is not int or value.get("schema") != 1
            or value.get("kind") != F39_PROOF_KIND or value.get("purpose") != PROOF_PURPOSE
            or value.get("consumer") != dict(consumer) or not isinstance(value.get("incident"), dict)
            or set(value["incident"]) != F39_INCIDENT_KEYS):
        raise IncidentBaselineError("f39_proof_binding_invalid")
    row = value["incident"]
    fixed = {
        "source_sha": F39_SOURCE_SHA, "release_slug": F39_RELEASE_SLUG,
        "deploy_run_id": F39_DEPLOY_RUN_ID, "deploy_run_attempt": F39_DEPLOY_ATTEMPT,
        "failed_job_id": str(F39_FAILED_JOB_ID), "failed_step": F39_FAILED_STEP,
        "security_run_id": F39_SECURITY_RUN_ID, "security_run_attempt": F39_SECURITY_RUN_ATTEMPT,
        "classifier_artifact_id": str(F39_SECURITY_ROUTE_ARTIFACT_ID),
        "classifier_artifact_digest": F39_SECURITY_ROUTE_ARTIFACT_DIGEST,
        "security_runtime_artifact_id": str(F39_SECURITY_RUNTIME_ARTIFACT_ID),
        "security_runtime_artifact_digest": F39_SECURITY_RUNTIME_ARTIFACT_DIGEST,
        "deploy_input_artifact_id": str(F39_DEPLOY_INPUT_ARTIFACT_ID),
        "deploy_input_artifact_digest": F39_DEPLOY_INPUT_ARTIFACT_DIGEST,
        "backup_run_id": F39_BACKUP_RUN_ID, "backup_run_attempt": F39_BACKUP_RUN_ATTEMPT,
        "backup_artifact_id": str(F39_BACKUP_ARTIFACT_ID),
        "backup_artifact_digest": F39_BACKUP_ARTIFACT_DIGEST,
        "autodeploy_run_id": F39_AUTO_RUN_ID, "autodeploy_run_attempt": F39_AUTO_RUN_ATTEMPT,
        "release_artifact_id": str(F39_RELEASE_ARTIFACT_ID),
        "release_artifact_digest": F39_RELEASE_ARTIFACT_DIGEST,
        "target_acceptance_artifact_id": str(F39_TARGET_ACCEPTANCE_ARTIFACT_ID),
        "target_acceptance_artifact_digest": F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST,
        "baseline_acceptance_artifact_id": str(F39_BASELINE_ACCEPTANCE_ARTIFACT_ID),
        "baseline_acceptance_artifact_digest": F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST,
        "candidate_handoff_artifact_id": str(F39_CANDIDATE_HANDOFF_ARTIFACT_ID),
        "candidate_handoff_artifact_digest": F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST,
        "actual_deployment_receipt_absent": "true", "host_tools_sha": HOST_TOOLS_SHA,
        "host_tools_handoff_artifact_id": str(F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID),
        "host_tools_handoff_artifact_digest": F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        "host_tools_bundle_artifact_id": str(F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID),
        "host_tools_bundle_artifact_digest": F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST,
        "previous_source_sha": F39_PREVIOUS_SOURCE_SHA,
        "previous_release_slug": F39_PREVIOUS_RELEASE_SLUG,
        "previous_release_artifact_id": str(F39_PREVIOUS_RELEASE_ARTIFACT_ID),
        "previous_release_artifact_digest": F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
    }
    if any(row.get(key) != expected for key, expected in fixed.items()):
        raise IncidentBaselineError("f39_proof_incident_mismatch")
    for key in F39_INCIDENT_KEYS:
        if not isinstance(row.get(key), str) or not row[key] or len(row[key]) > 512:
            raise IncidentBaselineError("f39_proof_incident_value_invalid")
    for key in ("classifier_manifest_digest", "backup_receipt_sha256", "release_archive_sha256",
                "release_json_sha256", "baseline_release_json_sha256", "baseline_receipt_sha256",
                "baseline_archive_sha256", "baseline_compatibility_receipt_sha256", "candidate_receipt_sha256",
                "candidate_unit_config_sha256", "opened_receipt_sha256", "host_proof_sha256",
                "host_readonly_output_sha256"):
        if _HEX_RE.fullmatch(row[key]) is None:
            raise IncidentBaselineError("f39_proof_incident_digest_invalid")
    for key in ("classifier_artifact_id", "security_runtime_artifact_id", "deploy_input_artifact_id",
                "backup_artifact_id", "release_artifact_id", "target_acceptance_artifact_id",
                "baseline_acceptance_artifact_id", "candidate_handoff_artifact_id",
                "host_tools_handoff_artifact_id", "host_tools_bundle_artifact_id",
                "previous_release_artifact_id"):
        if _ID_RE.fullmatch(row[key]) is None:
            raise IncidentBaselineError("f39_proof_incident_id_invalid")
    return value


def _api(env: Mapping[str, str]) -> GitHubBackupProofApi:
    if env.get("GITHUB_REPOSITORY") != REPOSITORY:
        raise IncidentBaselineError("repository_invalid")
    api_url = env.get("GITHUB_API_URL", "https://api.github.com")
    token = env.get("GH_TOKEN", "")
    client = GitHubBackupProofApi(REPOSITORY, api_url, token)
    client.set_deadline(time.monotonic() + 180.0, time.monotonic)
    return client


def _workflow(api: GitHubBackupProofApi, workflow_id: int, path: str, name: str) -> dict[str, Any]:
    value = api._json(f"/actions/workflows/{workflow_id}")
    if (not isinstance(value, dict) or value.get("id") != workflow_id or value.get("path") != path
            or value.get("name") != name or value.get("state") != "active"):
        raise IncidentBaselineError("workflow_identity_invalid")
    return value


def _run(api: GitHubBackupProofApi, run_id: str) -> dict[str, Any]:
    value = api.security_run(run_id)
    if not isinstance(value, dict) or value.get("id") != int(run_id):
        raise IncidentBaselineError("run_identity_invalid")
    return value


def _jobs(api: GitHubBackupProofApi, run_id: str, attempt: str,
          source_sha: str = INCIDENT_SOURCE_SHA) -> list[dict[str, Any]]:
    rows = api.security_jobs(run_id, attempt)
    if not rows or any(not isinstance(row, dict) for row in rows):
        raise IncidentBaselineError("jobs_invalid")
    ids = [row.get("id") for row in rows]
    if any(type(value) is not int or value <= 0 for value in ids) or len(ids) != len(set(ids)):
        raise IncidentBaselineError("jobs_ambiguous")
    for row in rows:
        if (row.get("run_id") != int(run_id) or row.get("head_sha") != source_sha
                or ("run_attempt" in row and row.get("run_attempt") != int(attempt))):
            raise IncidentBaselineError("job_run_binding_invalid")
    return rows


def _assert_run(run: Mapping[str, Any], *, run_id: str, attempt: str,
                workflow_id: int, sha: str, event: str, conclusion: str) -> None:
    if (run.get("id") != int(run_id) or run.get("run_attempt") != int(attempt)
            or run.get("workflow_id") != workflow_id or run.get("head_sha") != sha
            or run.get("head_branch") != "dev" or run.get("event") != event
            or run.get("status") != "completed" or run.get("conclusion") != conclusion):
        raise IncidentBaselineError("run_provenance_invalid")


def _assert_run_repository(run: Mapping[str, Any], *, path: str) -> None:
    repository = run.get("repository")
    head_repository = run.get("head_repository")
    if (run.get("path") != path or not isinstance(repository, dict)
            or repository.get("full_name") != REPOSITORY
            or not isinstance(head_repository, dict)
            or head_repository.get("full_name") != REPOSITORY):
        raise IncidentBaselineError("run_repository_or_path_invalid")


def _artifact(api: GitHubBackupProofApi, *, run_id: str, artifact_id: int,
              name: str, digest: str, expected_size: int | None = None,
              max_size: int = MAX_SMALL_ARTIFACT_BYTES,
              source_sha: str = INCIDENT_SOURCE_SHA) -> dict[str, Any]:
    rows = api.backup_artifacts(run_id)
    matches = [row for row in rows if isinstance(row, dict) and row.get("id") == artifact_id]
    if len(matches) != 1:
        raise IncidentBaselineError("artifact_missing_or_ambiguous")
    row = matches[0]
    if (row.get("name") != name or row.get("digest") != digest
            or type(row.get("size_in_bytes")) is not int or not 1 <= row["size_in_bytes"] <= max_size
            or (expected_size is not None and row["size_in_bytes"] != expected_size)
            or row.get("expired") is not False):
        raise IncidentBaselineError("artifact_identity_invalid")
    expires = row.get("expires_at")
    if not isinstance(expires, str):
        raise IncidentBaselineError("artifact_expiry_invalid")
    try:
        expiry = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    except ValueError:
        raise IncidentBaselineError("artifact_expiry_invalid") from None
    if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
        raise IncidentBaselineError("artifact_expired")
    linked = row.get("workflow_run")
    if (not isinstance(linked, dict) or linked.get("id") != int(run_id)
            or linked.get("head_sha") != source_sha or linked.get("head_branch") != "dev"):
        raise IncidentBaselineError("artifact_run_binding_invalid")
    return row


def _artifact_bytes(api: GitHubBackupProofApi, run_id: str, row: Mapping[str, Any]) -> bytes:
    raw = api.download_artifact(run_id, int(row["id"]), MAX_SMALL_ARTIFACT_BYTES)
    actual = hashlib.sha256(raw).hexdigest()
    expected = row.get("digest")
    if not isinstance(expected, str) or expected != f"sha256:{actual}":
        raise IncidentBaselineError("artifact_bytes_digest_invalid")
    return raw


def _single_zip_member(raw: bytes, *, expected_name: str, max_member_bytes: int = 65_536) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            rows = archive.infolist()
            if len(rows) != 1:
                raise IncidentBaselineError("artifact_inventory_invalid")
            item = rows[0]
            mode = (item.external_attr >> 16) & 0xFFFF
            if (item.filename != expected_name or item.is_dir() or item.flag_bits & 0x1
                    or (mode & 0o170000) not in {0, 0o100000}
                    or item.file_size > max_member_bytes or item.compress_size > len(raw)):
                raise IncidentBaselineError("artifact_member_invalid")
            content = archive.read(item)
    except IncidentBaselineError:
        raise
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
        raise IncidentBaselineError("artifact_zip_invalid") from None
    if len(content) != item.file_size:
        raise IncidentBaselineError("artifact_member_size_invalid")
    return content


def _closed_zip_members(raw: bytes, *, expected_names: frozenset[str],
                        max_member_bytes: int = 65_536) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            rows = archive.infolist()
            names = [item.filename for item in rows]
            if len(rows) != len(expected_names) or set(names) != set(expected_names) or len(names) != len(set(names)):
                raise IncidentBaselineError("artifact_inventory_invalid")
            result: dict[str, bytes] = {}
            for item in rows:
                mode = (item.external_attr >> 16) & 0xFFFF
                if (item.is_dir() or item.flag_bits & 0x1
                        or (mode & 0o170000) not in {0, 0o100000}
                        or item.file_size > max_member_bytes or item.compress_size > len(raw)):
                    raise IncidentBaselineError("artifact_member_invalid")
                content = archive.read(item)
                if len(content) != item.file_size:
                    raise IncidentBaselineError("artifact_member_size_invalid")
                result[item.filename] = content
    except IncidentBaselineError:
        raise
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
        raise IncidentBaselineError("artifact_zip_invalid") from None
    return result


def _job_by_id(rows: list[dict[str, Any]], job_id: int, name: str) -> dict[str, Any]:
    found = [row for row in rows if row.get("id") == job_id]
    if len(found) != 1 or found[0].get("name") != name:
        raise IncidentBaselineError("job_identity_invalid")
    return found[0]


def _assert_step(job: Mapping[str, Any], name: str, conclusion: str) -> None:
    steps = job.get("steps")
    if not isinstance(steps, list):
        raise IncidentBaselineError("job_steps_invalid")
    found = [step for step in steps if isinstance(step, dict) and step.get("name") == name]
    if len(found) != 1 or found[0].get("status") != "completed" or found[0].get("conclusion") != conclusion:
        raise IncidentBaselineError("job_step_invalid")


_DEPLOY_JOB_OUTCOMES = {
    "Validate deployment dispatch": "success",
    "Validate exact classifier artifact before build": "success",
    "Build deterministic host-tools bundle in CI": "success",
    "Verify immutable production host capabilities": "success",
    "Authenticate active production baseline and cumulative route": "skipped",
    "Publish exact non-runtime no-op source receipt": "skipped",
    "Authenticate exact report-only failed release and active baseline": "skipped",
    "Dispatch exact-target baseline runtime proof": "skipped",
    "Validate exact-target baseline runtime proof": "skipped",
    "Build immutable release artifact in CI": "skipped",
    "Build deploy-only immutable release artifact in CI": "success",
    "Validate exact security provenance": "success",
    "Production preflight": "skipped",
    "Verify and seal exact target and baseline archives": "success",
    "Exact target artifact acceptance": "success",
    "Exact baseline journeys and migration compatibility": "success",
    "Candidate acceptance required gate": "success",
    "Deploy production": "failure",
    "Dispatch automatic post-deploy live QA": "skipped",
}
_INCIDENT_SUCCESS_JOB_IDS = {
    "Validate deployment dispatch": 155482544320,
    "Build deterministic host-tools bundle in CI": 155482668050,
    "Validate exact classifier artifact before build": 155482668129,
    "Verify immutable production host capabilities": 155482832869,
    "Build deploy-only immutable release artifact in CI": 155482946599,
    "Validate exact security provenance": 155484562200,
    "Verify and seal exact target and baseline archives": 155484683073,
    "Exact baseline journeys and migration compatibility": 155484856429,
    "Exact target artifact acceptance": 155484856489,
    "Candidate acceptance required gate": 155487018962,
}


def _validate_incident_deploy_jobs(rows: list[dict[str, Any]]) -> None:
    by_name: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str) or name in by_name:
            raise IncidentBaselineError("deploy_jobs_ambiguous")
        by_name[name] = row
    if set(by_name) != set(_DEPLOY_JOB_OUTCOMES):
        raise IncidentBaselineError("deploy_job_inventory_invalid")
    for name, conclusion in _DEPLOY_JOB_OUTCOMES.items():
        job = by_name[name]
        if job.get("status") != "completed" or job.get("conclusion") != conclusion:
            raise IncidentBaselineError("deploy_job_outcome_invalid")
        expected_id = _INCIDENT_SUCCESS_JOB_IDS.get(name)
        if expected_id is not None and job.get("id") != expected_id:
            raise IncidentBaselineError("deploy_job_id_invalid")
        if "run_attempt" in job and job["run_attempt"] != 1:
            raise IncidentBaselineError("deploy_job_attempt_invalid")
    failed = _job_by_id(rows, INCIDENT_FAILED_JOB_ID, INCIDENT_FAILED_JOB_NAME)
    for name, result in (
        ("Run production preflight or deployment", "success"),
        ("Create exact actual-deployment mode receipt", "success"),
        ("Upload exact actual-deployment mode receipt", "success"),
        (INCIDENT_FAILED_STEP, "failure"),
        ("Mark production deployment successful", "skipped"),
        ("Mark production deployment failed", "success"),
        ("Remove production SSH material", "success"),
    ):
        _assert_step(failed, name, result)
    for step in failed.get("steps", []):
        if (not isinstance(step, dict)
                or step.get("conclusion") in {"failure", "cancelled", "timed_out", "action_required"}
                and step.get("name") != INCIDENT_FAILED_STEP):
            raise IncidentBaselineError("deploy_extra_step_failure")


def _validate_f39_deploy_jobs(rows: list[dict[str, Any]]) -> None:
    by_name: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str) or name in by_name:
            raise IncidentBaselineError("f39_deploy_jobs_ambiguous")
        by_name[name] = row
    if set(by_name) != set(_DEPLOY_JOB_OUTCOMES):
        raise IncidentBaselineError("f39_deploy_job_inventory_invalid")
    for name, conclusion in _DEPLOY_JOB_OUTCOMES.items():
        job = by_name[name]
        if job.get("status") != "completed" or job.get("conclusion") != conclusion:
            raise IncidentBaselineError("f39_deploy_job_outcome_invalid")
        if (job.get("run_id") != int(F39_DEPLOY_RUN_ID)
                or job.get("head_sha") != F39_SOURCE_SHA
                or ("run_attempt" in job and job.get("run_attempt") != int(F39_DEPLOY_ATTEMPT))):
            raise IncidentBaselineError("f39_deploy_job_binding_invalid")
    failed = _job_by_id(rows, F39_FAILED_JOB_ID, F39_FAILED_JOB_NAME)
    steps = failed.get("steps")
    if not isinstance(steps, list) or not steps or any(not isinstance(step, dict) for step in steps):
        raise IncidentBaselineError("f39_deploy_steps_invalid")
    failed_steps = [step for step in steps if step.get("conclusion") == "failure"]
    if (len(failed_steps) != 1 or failed_steps[0].get("name") != F39_FAILED_STEP
            or failed_steps[0].get("number") != 26
            or failed_steps[0].get("status") != "completed"):
        raise IncidentBaselineError("f39_deploy_failure_step_invalid")
    for step in steps:
        if (step.get("status") != "completed"
                or step.get("conclusion") in {"cancelled", "timed_out", "action_required"}
                or (step.get("conclusion") == "failure" and step is not failed_steps[0])):
            raise IncidentBaselineError("f39_deploy_extra_step_failure")
    for name, conclusion in (
        ("Create exact actual-deployment mode receipt", "skipped"),
        ("Upload exact actual-deployment mode receipt", "skipped"),
        ("Validate actual-deployment handoff outputs", "skipped"),
        ("Mark production deployment successful", "skipped"),
        ("Mark production deployment failed", "success"),
        ("Remove production SSH material", "success"),
    ):
        _assert_step(failed, name, conclusion)
    sealer = by_name["Verify and seal exact target and baseline archives"]
    for name in (
        "Verify and safely materialize the exact release artifact",
        "Authenticate and materialize the original active baseline artifact",
        "Seal exact target and baseline archives for parallel acceptance",
        "Upload authenticated E/P archive handoff",
        "Remove temporary candidate sealer material",
    ):
        _assert_step(sealer, name, "success")
    _assert_step(sealer, "Authenticate exact incident baseline input proof", "skipped")
    target_acceptance = by_name["Exact target artifact acceptance"]
    for name in (
        "Authenticate sealed inputs independently for target acceptance",
        "Run full journeys against the immutable candidate artifact",
        "Publish exact candidate acceptance receipt",
        "Remove candidate test state and private session material",
    ):
        _assert_step(target_acceptance, name, "success")
    baseline_acceptance = by_name["Exact baseline journeys and migration compatibility"]
    for name in (
        "Authenticate sealed inputs independently for baseline acceptance",
        "Revalidate original GitHub release artifact identities",
        "Run the full journey suite against the exact active baseline E artifact",
        "Prove exact E and P single-head Alembic inventory compatibility",
        "Publish baseline journey and compatibility receipts together",
        "Remove baseline acceptance data",
    ):
        _assert_step(baseline_acceptance, name, "success")
    _assert_step(by_name["Candidate acceptance required gate"],
                 "Confirm both required acceptance jobs passed", "success")


def _artifact_named(api: GitHubBackupProofApi, *, run_id: str, artifact_id: int,
                    name: str, digest: str, expected_size: int | None = None,
                    max_size: int = MAX_SMALL_ARTIFACT_BYTES,
                    source_sha: str) -> dict[str, Any]:
    rows = api.backup_artifacts(run_id)
    names = [row for row in rows if isinstance(row, dict) and row.get("name") == name]
    if (len(names) != 1 or names[0].get("id") != artifact_id):
        raise IncidentBaselineError("artifact_name_missing_or_ambiguous")
    return _artifact(api, run_id=run_id, artifact_id=artifact_id, name=name,
                     digest=digest, expected_size=expected_size, max_size=max_size,
                     source_sha=source_sha)


def _assert_artifact_name_absent(api: GitHubBackupProofApi, *, run_id: str, name: str) -> None:
    rows = api.backup_artifacts(run_id)
    if any(isinstance(row, dict) and row.get("name") == name for row in rows):
        raise IncidentBaselineError("unexpected_artifact_present")


def _receipt_expected(*, source_sha: str, release_slug: str, archive_sha: str,
                      outer_artifact_id: int, outer_artifact_digest: str,
                      archive_origin_run_id: str, archive_origin_attempt: str,
                      workflow_run_id: str, classifier_run_id: str,
                      receipt_sha256: str, receipt: Mapping[str, Any]) -> dict[str, str]:
    security_digest = receipt.get("security_provenance_digest")
    baseline_digest = receipt.get("baseline_runtime_proof_digest")
    return {
        "source_sha": source_sha, "release_slug": release_slug,
        "archive_sha256": archive_sha, "outer_artifact_id": str(outer_artifact_id),
        "outer_artifact_digest": outer_artifact_digest,
        "archive_origin_run_id": archive_origin_run_id,
        "archive_origin_run_attempt": archive_origin_attempt,
        "workflow_run_id": workflow_run_id, "workflow_run_attempt": "1",
        "classifier_run_id": classifier_run_id, "classifier_run_attempt": "1",
        "security_provenance_digest": "none" if security_digest is None else str(security_digest),
        "baseline_proof_digest": "none" if baseline_digest is None else str(baseline_digest),
        "candidate_receipt_sha256": receipt_sha256,
    }


def _validate_f39_acceptance_artifacts(api: GitHubBackupProofApi,
                                       host: Mapping[str, Any]) -> tuple[str, str, str]:
    target_artifact = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_TARGET_ACCEPTANCE_ARTIFACT_ID,
        name=f"platform-candidate-acceptance-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST,
        expected_size=F39_TARGET_ACCEPTANCE_ARTIFACT_SIZE,
        source_sha=F39_SOURCE_SHA,
    )
    target_zip = _artifact_bytes(api, F39_DEPLOY_RUN_ID, target_artifact)
    target_doc, target_raw = _json_member(target_zip, "gate-receipt.json", limit=1_000_000)
    target_receipt_sha = hashlib.sha256(target_raw).hexdigest()
    if target_raw != _canonical(target_doc) or target_receipt_sha != host.get("candidate_receipt_sha256"):
        raise IncidentBaselineError("f39_candidate_receipt_binding_invalid")
    try:
        validate_candidate_receipt(
            target_raw,
            expected=_receipt_expected(
                source_sha=F39_SOURCE_SHA, release_slug=F39_RELEASE_SLUG,
                archive_sha=str(host["archive_sha256"]),
                outer_artifact_id=F39_RELEASE_ARTIFACT_ID,
                outer_artifact_digest=F39_RELEASE_ARTIFACT_DIGEST,
                archive_origin_run_id=F39_DEPLOY_RUN_ID,
                archive_origin_attempt=F39_DEPLOY_ATTEMPT,
                workflow_run_id=F39_DEPLOY_RUN_ID,
                classifier_run_id=F39_SECURITY_RUN_ID,
                receipt_sha256=target_receipt_sha, receipt=target_doc,
            ),
        )
    except (ReceiptError, KeyError, TypeError, ValueError):
        raise IncidentBaselineError("f39_candidate_receipt_invalid") from None

    baseline_artifact = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_BASELINE_ACCEPTANCE_ARTIFACT_ID,
        name=f"platform-baseline-candidate-acceptance-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST,
        expected_size=F39_BASELINE_ACCEPTANCE_ARTIFACT_SIZE,
        source_sha=F39_SOURCE_SHA,
    )
    baseline_zip = _artifact_bytes(api, F39_DEPLOY_RUN_ID, baseline_artifact)
    members = _closed_zip_members(
        baseline_zip,
        expected_names=frozenset({"gate-receipt.json", "compatibility-receipt.json"}),
        max_member_bytes=1_000_000,
    )
    # The receipt is already a closed ZIP member; parse its bytes directly and
    # retain the exact bytes for the host-stored digest comparison.
    baseline_raw = members["gate-receipt.json"]
    baseline_doc = _parse_canonical_document(baseline_raw, "f39_baseline_receipt_invalid")
    compatibility_raw = members["compatibility-receipt.json"]
    compatibility_doc = _parse_canonical_document(
        compatibility_raw, "f39_baseline_compatibility_receipt_invalid",
    )
    baseline_receipt_sha = hashlib.sha256(baseline_raw).hexdigest()
    compatibility_sha = hashlib.sha256(compatibility_raw).hexdigest()
    if (baseline_receipt_sha != host.get("baseline_receipt_sha256")
            or compatibility_sha != host.get("baseline_compatibility_receipt_sha256")):
        raise IncidentBaselineError("f39_baseline_receipt_host_binding_invalid")
    baseline_archive_sha = baseline_doc.get("artifact_sha256")
    if not isinstance(baseline_archive_sha, str) or _HEX_RE.fullmatch(baseline_archive_sha) is None:
        raise IncidentBaselineError("f39_baseline_archive_digest_invalid")
    try:
        validate_candidate_receipt(
            baseline_raw,
            expected=_receipt_expected(
                source_sha=F39_PREVIOUS_SOURCE_SHA, release_slug=F39_PREVIOUS_RELEASE_SLUG,
                archive_sha=baseline_archive_sha,
                outer_artifact_id=F39_PREVIOUS_RELEASE_ARTIFACT_ID,
                outer_artifact_digest=F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
                archive_origin_run_id=F39_PREVIOUS_DEPLOY_RUN_ID,
                archive_origin_attempt="1", workflow_run_id=F39_DEPLOY_RUN_ID,
                classifier_run_id=F39_SECURITY_RUN_ID,
                receipt_sha256=baseline_receipt_sha, receipt=baseline_doc,
            ),
        )
    except (ReceiptError, KeyError, TypeError, ValueError):
        raise IncidentBaselineError("f39_baseline_receipt_invalid") from None
    if (target_doc.get("security_provenance_digest") != baseline_doc.get("security_provenance_digest")
            or target_doc.get("baseline_runtime_proof_digest") != baseline_doc.get("baseline_runtime_proof_digest")):
        raise IncidentBaselineError("f39_acceptance_provenance_disagrees")

    expected_baseline_identity = {
        "source_sha": F39_PREVIOUS_SOURCE_SHA, "release_slug": F39_PREVIOUS_RELEASE_SLUG,
        "artifact_sha256": baseline_archive_sha,
        "release_json_sha256": str(host["baseline_release_json_sha256"]),
        "outer_artifact_id": str(F39_PREVIOUS_RELEASE_ARTIFACT_ID),
        "outer_artifact_digest": F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
        "run_id": F39_PREVIOUS_DEPLOY_RUN_ID, "run_attempt": "1",
    }
    expected_candidate_identity = {
        "source_sha": F39_SOURCE_SHA, "release_slug": F39_RELEASE_SLUG,
        "artifact_sha256": str(host["archive_sha256"]),
        "release_json_sha256": str(host["release_json_sha256"]),
        "outer_artifact_id": str(F39_RELEASE_ARTIFACT_ID),
        "outer_artifact_digest": F39_RELEASE_ARTIFACT_DIGEST,
        "run_id": F39_DEPLOY_RUN_ID, "run_attempt": F39_DEPLOY_ATTEMPT,
    }
    expected_compatibility_keys = {"schema_version", "kind", "status", "baseline", "candidate", "alembic", "checks"}
    if (set(compatibility_doc) != expected_compatibility_keys
            or type(compatibility_doc.get("schema_version")) is not int
            or compatibility_doc.get("schema_version") != 1
            or compatibility_doc.get("kind") != "platform-candidate-baseline-compatibility"
            or compatibility_doc.get("status") != "passed"
            or compatibility_doc.get("baseline") != expected_baseline_identity
            or compatibility_doc.get("candidate") != expected_candidate_identity):
        raise IncidentBaselineError("f39_baseline_compatibility_binding_invalid")
    alembic = compatibility_doc.get("alembic")
    checks = compatibility_doc.get("checks")
    if (not isinstance(alembic, dict)
            or set(alembic) != {"baseline_head", "candidate_head", "baseline_revisions_sha256",
                                "candidate_revisions_sha256", "revision_count"}
            or not isinstance(alembic.get("baseline_head"), str)
            or alembic["baseline_head"] != alembic.get("candidate_head")
            or not isinstance(alembic.get("baseline_revisions_sha256"), str)
            or _HEX_RE.fullmatch(alembic["baseline_revisions_sha256"]) is None
            or alembic.get("baseline_revisions_sha256") != alembic.get("candidate_revisions_sha256")
            or type(alembic.get("revision_count")) is not int or alembic["revision_count"] <= 0
            or not isinstance(checks, dict)
            or checks != {"authenticated_archive_metadata": "passed", "release_manifest_identity": "passed",
                          "single_alembic_head": "passed", "exact_revision_inventory": "passed"}):
        raise IncidentBaselineError("f39_baseline_compatibility_result_invalid")
    return target_receipt_sha, baseline_receipt_sha, baseline_archive_sha


def authenticate_f39_incident_and_build_fields(
    env: Mapping[str, str], host: Mapping[str, Any], host_readonly_output_sha256: str,
) -> dict[str, str]:
    api = _api(env)
    consumer = {
        "deploy_run_id": env.get("GITHUB_RUN_ID", ""),
        "deploy_run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""),
        "target_sha": env.get("GITHUB_SHA", ""),
    }
    _validate_current_run(api, consumer, env)
    deploy_workflow = _workflow(api, DEPLOY_WORKFLOW_ID, DEPLOY_WORKFLOW_PATH, "Platform production deploy")
    security_workflow = _workflow(
        api, SECURITY_WORKFLOW_ID, ".github/workflows/platform-security.yml", "Platform security and build",
    )
    auto_workflow = api._json("/actions/workflows/platform-production-autodeploy.yml")
    if (not isinstance(auto_workflow, dict)
            or auto_workflow.get("path") != ".github/workflows/platform-production-autodeploy.yml"
            or auto_workflow.get("name") != "Platform production auto-deploy"
            or auto_workflow.get("state") != "active"):
        raise IncidentBaselineError("f39_autodeploy_workflow_invalid")
    backup_workflow = api.backup_workflow(".github/workflows/platform-production-backup.yml")
    if (backup_workflow.get("id") != BACKUP_WORKFLOW_ID
            or backup_workflow.get("path") != ".github/workflows/platform-production-backup.yml"
            or backup_workflow.get("state") != "active"):
        raise IncidentBaselineError("f39_backup_workflow_invalid")

    security_run = _run(api, F39_SECURITY_RUN_ID)
    _assert_run(security_run, run_id=F39_SECURITY_RUN_ID, attempt=F39_SECURITY_RUN_ATTEMPT,
                workflow_id=SECURITY_WORKFLOW_ID, sha=F39_SOURCE_SHA,
                event="push", conclusion="success")
    _assert_run_repository(security_run, path=".github/workflows/platform-security.yml")
    security_jobs = _jobs(api, F39_SECURITY_RUN_ID, F39_SECURITY_RUN_ATTEMPT, F39_SOURCE_SHA)
    if (len(security_jobs) != 24
            or any(job.get("status") != "completed"
                   or job.get("conclusion") not in {"success", "skipped"}
                   for job in security_jobs)):
        raise IncidentBaselineError("f39_security_job_inventory_invalid")
    route_artifact = _artifact_named(
        api, run_id=F39_SECURITY_RUN_ID, artifact_id=F39_SECURITY_ROUTE_ARTIFACT_ID,
        name=f"platform-ci-route-{F39_SECURITY_RUN_ID}-{F39_SECURITY_RUN_ATTEMPT}",
        digest=F39_SECURITY_ROUTE_ARTIFACT_DIGEST,
        expected_size=F39_SECURITY_ROUTE_ARTIFACT_SIZE, source_sha=F39_SOURCE_SHA,
    )
    route_bytes = _artifact_bytes(api, F39_SECURITY_RUN_ID, route_artifact)
    scratch_root = env.get("RUNNER_TEMP")
    if not scratch_root:
        raise IncidentBaselineError("scratch_root_missing")
    with tempfile.TemporaryDirectory(prefix="incident-f39-baseline-", dir=scratch_root) as temporary:
        route_path = Path(temporary) / "classifier.zip"
        descriptor = os.open(route_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(route_bytes)
        route_manifest = validate_manifest(route_path, target_sha=F39_SOURCE_SHA)
    if route_manifest.get("deployable") is not True or route_manifest.get("event") != "push":
        raise IncidentBaselineError("f39_classifier_not_deployable")
    runtime_artifact = _artifact_named(
        api, run_id=F39_SECURITY_RUN_ID, artifact_id=F39_SECURITY_RUNTIME_ARTIFACT_ID,
        name=f"platform-release-runtime-proof-{F39_SECURITY_RUN_ID}-{F39_SECURITY_RUN_ATTEMPT}",
        digest=F39_SECURITY_RUNTIME_ARTIFACT_DIGEST,
        expected_size=F39_SECURITY_RUNTIME_ARTIFACT_SIZE, source_sha=F39_SOURCE_SHA,
    )
    del runtime_artifact
    validate_recovery_source_security_gates(
        security_workflow, security_run, security_jobs, _statuses(api, F39_SOURCE_SHA),
        expected_run_id=int(F39_SECURITY_RUN_ID), expected_attempt=int(F39_SECURITY_RUN_ATTEMPT),
        expected_target_sha=F39_SOURCE_SHA, route_manifest=route_manifest,
    )

    auto_run = _run(api, F39_AUTO_RUN_ID)
    _assert_run_repository(auto_run, path=".github/workflows/platform-production-autodeploy.yml")
    auto_jobs = _jobs(api, F39_AUTO_RUN_ID, F39_AUTO_RUN_ATTEMPT, F39_SOURCE_SHA)
    validate_autodeploy_dispatch(
        auto_workflow, auto_run, auto_jobs, expected_run_id=int(F39_AUTO_RUN_ID),
        expected_attempt=int(F39_AUTO_RUN_ATTEMPT), expected_target_sha=F39_SOURCE_SHA,
    )
    auto_backup_jobs = [job for job in auto_jobs
                        if job.get("name") == "Verify exact source-bound restore-verified backup"]
    if (len(auto_backup_jobs) != 1 or auto_backup_jobs[0].get("status") != "completed"
            or auto_backup_jobs[0].get("conclusion") != "success"):
        raise IncidentBaselineError("f39_auto_backup_gate_invalid")
    _assert_step(auto_backup_jobs[0], "Verify exact source-bound restore-verified backup", "success")

    backup_run = _run(api, F39_BACKUP_RUN_ID)
    _assert_run(backup_run, run_id=F39_BACKUP_RUN_ID, attempt=F39_BACKUP_RUN_ATTEMPT,
                workflow_id=BACKUP_WORKFLOW_ID, sha=F39_SOURCE_SHA,
                event="workflow_dispatch", conclusion="success")
    _assert_run_repository(backup_run, path=".github/workflows/platform-production-backup.yml")
    expected_title = f"Platform backup/probe create s{F39_SECURITY_RUN_ID}.{F39_SECURITY_RUN_ATTEMPT} {F39_SOURCE_SHA}"
    if backup_run.get("display_title") != expected_title:
        raise IncidentBaselineError("f39_backup_run_title_invalid")
    backup_jobs = _jobs(api, F39_BACKUP_RUN_ID, F39_BACKUP_RUN_ATTEMPT, F39_SOURCE_SHA)
    backup_job = _job_by_id(backup_jobs, F39_BACKUP_JOB_ID, "Create restore-verified backup")
    if backup_job.get("status") != "completed" or backup_job.get("conclusion") != "success":
        raise IncidentBaselineError("f39_backup_producer_invalid")
    backup_artifact = _artifact_named(
        api, run_id=F39_BACKUP_RUN_ID, artifact_id=F39_BACKUP_ARTIFACT_ID,
        name=f"platform-backup-success-{F39_BACKUP_RUN_ID}-{F39_BACKUP_RUN_ATTEMPT}",
        digest=F39_BACKUP_ARTIFACT_DIGEST, expected_size=F39_BACKUP_ARTIFACT_SIZE,
        source_sha=F39_SOURCE_SHA,
    )
    backup_zip = _artifact_bytes(api, F39_BACKUP_RUN_ID, backup_artifact)
    backup_receipt_raw = _single_zip_member(
        backup_zip, expected_name="platform-backup-success-receipt.json", max_member_bytes=4096,
    )
    binding = BackupBinding(REPOSITORY, "refs/heads/dev", F39_SECURITY_RUN_ID,
                            F39_SECURITY_RUN_ATTEMPT, F39_SOURCE_SHA)
    validate_receipt_archive(backup_zip, F39_BACKUP_ARTIFACT_DIGEST, binding,
                             backup_run_id=F39_BACKUP_RUN_ID,
                             backup_run_attempt=F39_BACKUP_RUN_ATTEMPT)

    deploy_run = _run(api, F39_DEPLOY_RUN_ID)
    _assert_run(deploy_run, run_id=F39_DEPLOY_RUN_ID, attempt=F39_DEPLOY_ATTEMPT,
                workflow_id=DEPLOY_WORKFLOW_ID, sha=F39_SOURCE_SHA,
                event="workflow_dispatch", conclusion="failure")
    _assert_run_repository(deploy_run, path=DEPLOY_WORKFLOW_PATH)
    deploy_jobs = _jobs(api, F39_DEPLOY_RUN_ID, F39_DEPLOY_ATTEMPT, F39_SOURCE_SHA)
    _validate_f39_deploy_jobs(deploy_jobs)
    validate_failed_report_deployment(
        deploy_workflow, deploy_run, deploy_jobs, _statuses(api, F39_SOURCE_SHA),
        expected_run_id=int(F39_DEPLOY_RUN_ID), expected_attempt=int(F39_DEPLOY_ATTEMPT),
        expected_target_sha=F39_SOURCE_SHA,
    )

    deploy_input = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_DEPLOY_INPUT_ARTIFACT_ID,
        name=f"platform-production-deploy-input-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_DEPLOY_INPUT_ARTIFACT_DIGEST, expected_size=F39_DEPLOY_INPUT_ARTIFACT_SIZE,
        source_sha=F39_SOURCE_SHA,
    )
    deploy_input_zip = _artifact_bytes(api, F39_DEPLOY_RUN_ID, deploy_input)
    deploy_input_doc, _ = _json_member(
        deploy_input_zip, "platform-production-deploy-input.json", limit=16_384,
    )
    try:
        deploy_payload = validate_deployment_payload(deploy_input_doc)
    except (ValueError, TypeError, KeyError):
        raise IncidentBaselineError("f39_deploy_input_invalid") from None
    if (deploy_payload.get("mode") != "preflight"
            or deploy_payload.get("target_sha") != F39_SOURCE_SHA
            or deploy_payload.get("release_slug") != F39_RELEASE_SLUG
            or deploy_payload.get("classifier_run_id") != F39_SECURITY_RUN_ID
            or deploy_payload.get("classifier_run_attempt") != F39_SECURITY_RUN_ATTEMPT):
        raise IncidentBaselineError("f39_deploy_input_binding_invalid")

    host_handoff = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID,
        name=f"platform-host-tools-handoff-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        expected_size=F39_HOST_TOOLS_HANDOFF_ARTIFACT_SIZE, source_sha=F39_SOURCE_SHA,
    )
    host_handoff_zip = _artifact_bytes(api, F39_DEPLOY_RUN_ID, host_handoff)
    host_handoff_doc, _ = _json_member(host_handoff_zip, "platform-host-tools-handoff.json", limit=16_384)
    try:
        host_tools = validate_host_tools_payload(host_handoff_doc)
    except (ValueError, TypeError, KeyError):
        raise IncidentBaselineError("f39_host_tools_handoff_invalid") from None
    if (host_tools.get("target_sha") != F39_SOURCE_SHA
            or host_tools.get("host_tools_sha") != HOST_TOOLS_SHA
            or host_tools.get("producer_workflow_path") != DEPLOY_WORKFLOW_PATH
            or host_tools.get("producer_run_id") != F39_DEPLOY_RUN_ID
            or host_tools.get("producer_run_attempt") != F39_DEPLOY_ATTEMPT
            or host_tools.get("producer_job_id") != "155646942891"):
        raise IncidentBaselineError("f39_host_tools_handoff_binding_invalid")
    host_bundle_name = f"platform-host-tools-bundle-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}"
    if (host_tools.get("artifact_id") != str(F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID)
            or host_tools.get("artifact_name") != host_bundle_name):
        raise IncidentBaselineError("f39_host_tools_bundle_reference_invalid")
    _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID,
        name=host_bundle_name, digest=F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST,
        expected_size=F39_HOST_TOOLS_BUNDLE_ARTIFACT_SIZE, max_size=8 * 1024 * 1024,
        source_sha=F39_SOURCE_SHA,
    )

    release_artifact = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_RELEASE_ARTIFACT_ID,
        name=f"platform-release-artifact-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_RELEASE_ARTIFACT_DIGEST, expected_size=F39_RELEASE_ARTIFACT_SIZE,
        max_size=MAX_RELEASE_ARTIFACT_BYTES, source_sha=F39_SOURCE_SHA,
    )
    del release_artifact
    candidate_handoff = _artifact_named(
        api, run_id=F39_DEPLOY_RUN_ID, artifact_id=F39_CANDIDATE_HANDOFF_ARTIFACT_ID,
        name=f"platform-candidate-acceptance-inputs-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
        digest=F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST,
        expected_size=F39_CANDIDATE_HANDOFF_ARTIFACT_SIZE,
        max_size=256 * 1024 * 1024, source_sha=F39_SOURCE_SHA,
    )
    del candidate_handoff
    previous_release_artifact = _artifact_named(
        api, run_id=F39_PREVIOUS_DEPLOY_RUN_ID,
        artifact_id=F39_PREVIOUS_RELEASE_ARTIFACT_ID,
        name=f"platform-release-artifact-{F39_PREVIOUS_DEPLOY_RUN_ID}-1",
        digest=F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
        expected_size=F39_PREVIOUS_RELEASE_ARTIFACT_SIZE,
        max_size=MAX_RELEASE_ARTIFACT_BYTES, source_sha=F39_PREVIOUS_SOURCE_SHA,
    )
    del previous_release_artifact
    target_receipt_sha, baseline_receipt_sha, baseline_archive_sha = _validate_f39_acceptance_artifacts(
        api, host,
    )
    _assert_artifact_name_absent(
        api, run_id=F39_DEPLOY_RUN_ID,
        name=f"platform-actual-deployment-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
    )
    _assert_artifact_name_absent(
        api, run_id=F39_DEPLOY_RUN_ID,
        name=f"platform-actual-deployment-reconciliation-{F39_DEPLOY_RUN_ID}-{F39_DEPLOY_ATTEMPT}",
    )

    manifest_digest = route_manifest.get("digest")
    if not isinstance(manifest_digest, str) or _HEX_RE.fullmatch(manifest_digest) is None:
        raise IncidentBaselineError("f39_classifier_manifest_digest_invalid")
    return {
        "source_sha": F39_SOURCE_SHA,
        "release_slug": F39_RELEASE_SLUG,
        "deploy_run_id": F39_DEPLOY_RUN_ID,
        "deploy_run_attempt": F39_DEPLOY_ATTEMPT,
        "failed_job_id": str(F39_FAILED_JOB_ID),
        "failed_step": F39_FAILED_STEP,
        "security_run_id": F39_SECURITY_RUN_ID,
        "security_run_attempt": F39_SECURITY_RUN_ATTEMPT,
        "classifier_artifact_id": str(F39_SECURITY_ROUTE_ARTIFACT_ID),
        "classifier_artifact_digest": F39_SECURITY_ROUTE_ARTIFACT_DIGEST,
        "classifier_manifest_digest": manifest_digest,
        "security_runtime_artifact_id": str(F39_SECURITY_RUNTIME_ARTIFACT_ID),
        "security_runtime_artifact_digest": F39_SECURITY_RUNTIME_ARTIFACT_DIGEST,
        "deploy_input_artifact_id": str(F39_DEPLOY_INPUT_ARTIFACT_ID),
        "deploy_input_artifact_digest": F39_DEPLOY_INPUT_ARTIFACT_DIGEST,
        "backup_run_id": F39_BACKUP_RUN_ID,
        "backup_run_attempt": F39_BACKUP_RUN_ATTEMPT,
        "backup_artifact_id": str(F39_BACKUP_ARTIFACT_ID),
        "backup_artifact_digest": F39_BACKUP_ARTIFACT_DIGEST,
        "backup_receipt_sha256": hashlib.sha256(backup_receipt_raw).hexdigest(),
        "autodeploy_run_id": F39_AUTO_RUN_ID,
        "autodeploy_run_attempt": F39_AUTO_RUN_ATTEMPT,
        "release_artifact_id": str(F39_RELEASE_ARTIFACT_ID),
        "release_artifact_digest": F39_RELEASE_ARTIFACT_DIGEST,
        "release_archive_sha256": str(host["archive_sha256"]),
        "release_json_sha256": str(host["release_json_sha256"]),
        "target_acceptance_artifact_id": str(F39_TARGET_ACCEPTANCE_ARTIFACT_ID),
        "target_acceptance_artifact_digest": F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST,
        "baseline_acceptance_artifact_id": str(F39_BASELINE_ACCEPTANCE_ARTIFACT_ID),
        "baseline_acceptance_artifact_digest": F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST,
        "candidate_handoff_artifact_id": str(F39_CANDIDATE_HANDOFF_ARTIFACT_ID),
        "candidate_handoff_artifact_digest": F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST,
        "actual_deployment_receipt_absent": "true",
        "host_tools_sha": HOST_TOOLS_SHA,
        "host_tools_handoff_artifact_id": str(F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID),
        "host_tools_handoff_artifact_digest": F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        "host_tools_bundle_artifact_id": str(F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID),
        "host_tools_bundle_artifact_digest": F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST,
        "previous_source_sha": F39_PREVIOUS_SOURCE_SHA,
        "previous_release_slug": F39_PREVIOUS_RELEASE_SLUG,
        "previous_release_artifact_id": str(F39_PREVIOUS_RELEASE_ARTIFACT_ID),
        "previous_release_artifact_digest": F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
        "baseline_release_json_sha256": str(host["baseline_release_json_sha256"]),
        "baseline_archive_sha256": baseline_archive_sha,
        "baseline_receipt_sha256": baseline_receipt_sha,
        "baseline_compatibility_receipt_sha256": str(host["baseline_compatibility_receipt_sha256"]),
        "candidate_receipt_sha256": target_receipt_sha,
        "candidate_unit_config_sha256": str(host["candidate_unit_config_sha256"]),
        "opened_receipt_sha256": str(host["opened_receipt_sha256"]),
        "host_proof_sha256": str(host["host_proof_sha256"]),
        "host_readonly_output_sha256": host_readonly_output_sha256,
    }


def _statuses(api: GitHubBackupProofApi, sha: str) -> list[dict[str, Any]]:
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise IncidentBaselineError("status_sha_invalid")
    statuses: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for page in range(1, 11):
        value = api._json(
            f"/commits/{sha}/statuses?per_page=100&page={page}",
            max_bytes=1_048_576,
        )
        if not isinstance(value, list) or len(value) > 100:
            raise IncidentBaselineError("statuses_invalid")
        for item in value:
            if not isinstance(item, dict):
                raise IncidentBaselineError("statuses_invalid")
            status_id = item.get("id")
            if type(status_id) is not int or status_id <= 0 or status_id in seen_ids:
                raise IncidentBaselineError("status_identity_invalid")
            seen_ids.add(status_id)
            statuses.append(item)
        if len(value) < 100:
            return statuses
    raise IncidentBaselineError("statuses_pagination_exceeded")


def _json_member(raw: bytes, member: str, *, limit: int = 65_536) -> tuple[dict[str, Any], bytes]:
    content = _single_zip_member(raw, expected_name=member, max_member_bytes=limit)
    try:
        value = json.loads(content.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError):
        raise IncidentBaselineError("artifact_json_invalid") from None
    if not isinstance(value, dict):
        raise IncidentBaselineError("artifact_json_invalid")
    return value, content


def _parse_canonical_document(raw: bytes, refusal: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError):
        raise IncidentBaselineError(refusal) from None
    if not isinstance(value, dict) or raw != _canonical(value):
        raise IncidentBaselineError(refusal)
    return value


def _validate_current_run(api: GitHubBackupProofApi, consumer: Mapping[str, str],
                          env: Mapping[str, str]) -> dict[str, Any]:
    if env.get("GITHUB_ACTOR") != "github-actions[bot]":
        raise IncidentBaselineError("consumer_actor_invalid")
    run = _run(api, consumer["deploy_run_id"])
    if (run.get("workflow_id") != DEPLOY_WORKFLOW_ID
            or run.get("run_attempt") != int(consumer["deploy_run_attempt"])
            or run.get("head_sha") != consumer["target_sha"]
            or run.get("head_branch") != "dev" or run.get("event") != "workflow_dispatch"
            or run.get("status") not in {"in_progress", "queued", "waiting"}
            or run.get("conclusion") is not None):
        raise IncidentBaselineError("consumer_run_identity_invalid")
    _assert_run_repository(run, path=DEPLOY_WORKFLOW_PATH)
    return run


def authenticate_incident_and_build_fields(
    env: Mapping[str, str], host: Mapping[str, Any], host_readonly_output_sha256: str,
) -> dict[str, str]:
    api = _api(env)
    _validate_current_run(api, {
        "deploy_run_id": env.get("GITHUB_RUN_ID", ""),
        "deploy_run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""),
        "target_sha": env.get("GITHUB_SHA", ""),
    }, env)
    deploy_workflow = _workflow(api, DEPLOY_WORKFLOW_ID, DEPLOY_WORKFLOW_PATH, "Platform production deploy")
    security_workflow = _workflow(api, SECURITY_WORKFLOW_ID,
                                  ".github/workflows/platform-security.yml", "Platform security and build")
    auto_workflow = api._json("/actions/workflows/platform-production-autodeploy.yml")
    if (not isinstance(auto_workflow, dict)
            or auto_workflow.get("path") != ".github/workflows/platform-production-autodeploy.yml"
            or auto_workflow.get("name") != "Platform production auto-deploy"
            or auto_workflow.get("state") != "active"):
        raise IncidentBaselineError("autodeploy_workflow_identity_invalid")
    backup_workflow = api.backup_workflow(".github/workflows/platform-production-backup.yml")
    if (backup_workflow.get("id") != BACKUP_WORKFLOW_ID
            or backup_workflow.get("path") != ".github/workflows/platform-production-backup.yml"
            or backup_workflow.get("state") != "active"):
        raise IncidentBaselineError("backup_workflow_identity_invalid")

    security_run = _run(api, SECURITY_RUN_ID)
    _assert_run(security_run, run_id=SECURITY_RUN_ID, attempt=SECURITY_RUN_ATTEMPT,
                workflow_id=SECURITY_WORKFLOW_ID, sha=INCIDENT_SOURCE_SHA,
                event="push", conclusion="success")
    _assert_run_repository(security_run, path=".github/workflows/platform-security.yml")
    security_jobs = _jobs(api, SECURITY_RUN_ID, SECURITY_RUN_ATTEMPT)
    if (len(security_jobs) != 24
            or any(job.get("status") != "completed"
                   or job.get("conclusion") not in {"success", "skipped"}
                   for job in security_jobs)):
        raise IncidentBaselineError("security_job_inventory_or_outcome_invalid")
    route_artifact = _artifact(
        api, run_id=SECURITY_RUN_ID, artifact_id=SECURITY_ROUTE_ARTIFACT_ID,
        name=f"platform-ci-route-{SECURITY_RUN_ID}-{SECURITY_RUN_ATTEMPT}",
        digest=SECURITY_ROUTE_ARTIFACT_DIGEST, expected_size=602,
    )
    route_bytes = _artifact_bytes(api, SECURITY_RUN_ID, route_artifact)
    scratch_root = env.get("RUNNER_TEMP")
    if not scratch_root:
        raise IncidentBaselineError("scratch_root_missing")
    with tempfile.TemporaryDirectory(prefix="incident-baseline-", dir=scratch_root) as temporary:
        archive_path = Path(temporary) / "classifier.zip"
        fd = os.open(archive_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(route_bytes)
        route_manifest = validate_manifest(archive_path, target_sha=INCIDENT_SOURCE_SHA)
    if route_manifest.get("deployable") is not True or route_manifest.get("event") != "push":
        raise IncidentBaselineError("classifier_route_not_deployable")
    validate_recovery_source_security_gates(
        security_workflow, security_run, security_jobs, _statuses(api, INCIDENT_SOURCE_SHA),
        expected_run_id=int(SECURITY_RUN_ID), expected_attempt=int(SECURITY_RUN_ATTEMPT),
        expected_target_sha=INCIDENT_SOURCE_SHA, route_manifest=route_manifest,
    )

    auto_run = _run(api, AUTO_RUN_ID)
    _assert_run_repository(auto_run, path=".github/workflows/platform-production-autodeploy.yml")
    auto_jobs = _jobs(api, AUTO_RUN_ID, AUTO_RUN_ATTEMPT)
    validate_autodeploy_dispatch(
        auto_workflow, auto_run, auto_jobs, expected_run_id=int(AUTO_RUN_ID),
        expected_attempt=int(AUTO_RUN_ATTEMPT), expected_target_sha=INCIDENT_SOURCE_SHA,
    )
    backup_proof_jobs = [job for job in auto_jobs if job.get("name") == "Verify exact source-bound restore-verified backup"]
    if len(backup_proof_jobs) != 1:
        raise IncidentBaselineError("autodeploy_backup_gate_missing")
    backup_proof_job = backup_proof_jobs[0]
    if backup_proof_job.get("status") != "completed" or backup_proof_job.get("conclusion") != "success":
        raise IncidentBaselineError("autodeploy_backup_gate_failed")
    _assert_step(backup_proof_job, "Verify exact source-bound restore-verified backup", "success")

    backup_run = _run(api, BACKUP_RUN_ID)
    _assert_run(backup_run, run_id=BACKUP_RUN_ID, attempt=BACKUP_RUN_ATTEMPT,
                workflow_id=BACKUP_WORKFLOW_ID, sha=INCIDENT_SOURCE_SHA,
                event="workflow_dispatch", conclusion="success")
    _assert_run_repository(backup_run, path=".github/workflows/platform-production-backup.yml")
    expected_title = f"Platform backup/probe create s{SECURITY_RUN_ID}.{SECURITY_RUN_ATTEMPT} {INCIDENT_SOURCE_SHA}"
    if backup_run.get("display_title") != expected_title:
        raise IncidentBaselineError("backup_run_title_invalid")
    backup_jobs = _jobs(api, BACKUP_RUN_ID, BACKUP_RUN_ATTEMPT)
    backup_job = _job_by_id(backup_jobs, BACKUP_JOB_ID, "Create restore-verified backup")
    if backup_job.get("status") != "completed" or backup_job.get("conclusion") != "success":
        raise IncidentBaselineError("backup_producer_failed")
    backup_artifact = _artifact(
        api, run_id=BACKUP_RUN_ID, artifact_id=BACKUP_ARTIFACT_ID,
        name=f"platform-backup-success-{BACKUP_RUN_ID}-{BACKUP_RUN_ATTEMPT}",
        digest=BACKUP_ARTIFACT_DIGEST, expected_size=986,
    )
    backup_zip = _artifact_bytes(api, BACKUP_RUN_ID, backup_artifact)
    backup_receipt_raw = _single_zip_member(
        backup_zip, expected_name="platform-backup-success-receipt.json", max_member_bytes=4096,
    )
    backup_binding = BackupBinding(REPOSITORY, "refs/heads/dev", SECURITY_RUN_ID,
                                   SECURITY_RUN_ATTEMPT, INCIDENT_SOURCE_SHA)
    validate_receipt_archive(backup_zip, BACKUP_ARTIFACT_DIGEST, backup_binding,
                             backup_run_id=BACKUP_RUN_ID,
                             backup_run_attempt=BACKUP_RUN_ATTEMPT)
    deploy_run = _run(api, INCIDENT_DEPLOY_RUN_ID)
    _assert_run(deploy_run, run_id=INCIDENT_DEPLOY_RUN_ID, attempt=INCIDENT_DEPLOY_ATTEMPT,
                workflow_id=DEPLOY_WORKFLOW_ID, sha=INCIDENT_SOURCE_SHA,
                event="workflow_dispatch", conclusion="failure")
    _assert_run_repository(deploy_run, path=DEPLOY_WORKFLOW_PATH)
    deploy_jobs = _jobs(api, INCIDENT_DEPLOY_RUN_ID, INCIDENT_DEPLOY_ATTEMPT)
    validate_failed_report_deployment(
        deploy_workflow, deploy_run, deploy_jobs, _statuses(api, INCIDENT_SOURCE_SHA),
        expected_run_id=int(INCIDENT_DEPLOY_RUN_ID), expected_attempt=int(INCIDENT_DEPLOY_ATTEMPT),
        expected_target_sha=INCIDENT_SOURCE_SHA,
    )
    _validate_incident_deploy_jobs(deploy_jobs)
    deploy_input_artifact = _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=DEPLOY_INPUT_ARTIFACT_ID,
        name=f"platform-production-deploy-input-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}",
        digest=DEPLOY_INPUT_ARTIFACT_DIGEST, expected_size=420,
    )
    deploy_input_zip = _artifact_bytes(api, INCIDENT_DEPLOY_RUN_ID, deploy_input_artifact)
    deploy_input_doc, _ = _json_member(
        deploy_input_zip, "platform-production-deploy-input.json", limit=65_536,
    )
    try:
        deploy_input = validate_deployment_payload(deploy_input_doc)
    except (ValueError, TypeError, KeyError):
        raise IncidentBaselineError("deploy_input_invalid") from None
    if (deploy_input.get("mode") != "preflight" or deploy_input.get("target_sha") != INCIDENT_SOURCE_SHA
            or deploy_input.get("release_slug") != INCIDENT_RELEASE_SLUG
            or deploy_input.get("classifier_run_id") != SECURITY_RUN_ID
            or deploy_input.get("classifier_run_attempt") != SECURITY_RUN_ATTEMPT):
        raise IncidentBaselineError("deploy_input_binding_invalid")

    handoff_artifact = _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=HOST_TOOLS_HANDOFF_ARTIFACT_ID,
        name=f"platform-host-tools-handoff-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}",
        digest=HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST, expected_size=743,
    )
    handoff_zip = _artifact_bytes(api, INCIDENT_DEPLOY_RUN_ID, handoff_artifact)
    handoff_doc, _ = _json_member(handoff_zip, "platform-host-tools-handoff.json", limit=16_384)
    try:
        handoff = validate_host_tools_payload(handoff_doc)
    except (ValueError, TypeError, KeyError):
        raise IncidentBaselineError("host_tools_handoff_invalid") from None
    if (handoff.get("target_sha") != INCIDENT_SOURCE_SHA or handoff.get("host_tools_sha") != HOST_TOOLS_SHA
            or handoff.get("producer_workflow_path") != DEPLOY_WORKFLOW_PATH
            or handoff.get("producer_run_id") != INCIDENT_DEPLOY_RUN_ID
            or handoff.get("producer_run_attempt") != INCIDENT_DEPLOY_ATTEMPT
            or handoff.get("producer_job_id") != "155482668050"):
        raise IncidentBaselineError("host_tools_handoff_binding_invalid")
    bundle_name = f"platform-host-tools-bundle-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}"
    if (handoff.get("artifact_id") != str(HOST_TOOLS_BUNDLE_ARTIFACT_ID)
            or handoff.get("artifact_name") != bundle_name):
        raise IncidentBaselineError("host_tools_bundle_identity_invalid")
    _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=HOST_TOOLS_BUNDLE_ARTIFACT_ID,
        name=bundle_name, digest=f"sha256:{handoff['artifact_digest']}",
        expected_size=int(handoff["artifact_size"]), max_size=8 * 1024 * 1024,
    )
    receipt_artifact = _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=ACTUAL_RECEIPT_ARTIFACT_ID,
        name=f"platform-actual-deployment-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}",
        digest=ACTUAL_RECEIPT_ARTIFACT_DIGEST, expected_size=401,
    )
    receipt_zip = _artifact_bytes(api, INCIDENT_DEPLOY_RUN_ID, receipt_artifact)
    receipt_raw = _single_zip_member(
        receipt_zip, expected_name="actual-deployment-receipt.json", max_member_bytes=4096,
    )
    try:
        receipt = json.loads(receipt_raw.decode("ascii"), object_pairs_hook=_unique_object)
        mode = validate_actual_deploy_receipt(
            receipt, repository=REPOSITORY, run_id=int(INCIDENT_DEPLOY_RUN_ID),
            attempt=int(INCIDENT_DEPLOY_ATTEMPT), source_sha=INCIDENT_SOURCE_SHA,
        )
    except (UnicodeError, json.JSONDecodeError, ValueError, TypeError, KeyError):
        raise IncidentBaselineError("actual_deploy_receipt_invalid") from None
    if mode != "deploy" or receipt.get("release_slug") != INCIDENT_RELEASE_SLUG:
        raise IncidentBaselineError("actual_deploy_receipt_mode_or_slug_invalid")
    _artifact(
        api, run_id=INCIDENT_DEPLOY_RUN_ID, artifact_id=RELEASE_ARTIFACT_ID,
        name=f"platform-release-artifact-{INCIDENT_DEPLOY_RUN_ID}-{INCIDENT_DEPLOY_ATTEMPT}",
        digest=RELEASE_ARTIFACT_DIGEST, expected_size=74_368_096,
        max_size=MAX_RELEASE_ARTIFACT_BYTES,
    )
    manifest_digest = route_manifest.get("digest")
    if not isinstance(manifest_digest, str) or _HEX_RE.fullmatch(manifest_digest) is None:
        raise IncidentBaselineError("classifier_manifest_digest_invalid")
    return {
        "source_sha": INCIDENT_SOURCE_SHA,
        "release_slug": INCIDENT_RELEASE_SLUG,
        "deploy_run_id": INCIDENT_DEPLOY_RUN_ID,
        "deploy_run_attempt": INCIDENT_DEPLOY_ATTEMPT,
        "failed_job_id": str(INCIDENT_FAILED_JOB_ID),
        "failed_step": INCIDENT_FAILED_STEP,
        "security_run_id": SECURITY_RUN_ID,
        "security_run_attempt": SECURITY_RUN_ATTEMPT,
        "classifier_manifest_digest": manifest_digest,
        "backup_run_id": BACKUP_RUN_ID,
        "backup_run_attempt": BACKUP_RUN_ATTEMPT,
        "backup_artifact_id": str(BACKUP_ARTIFACT_ID),
        "backup_artifact_digest": BACKUP_ARTIFACT_DIGEST,
        "backup_receipt_sha256": hashlib.sha256(backup_receipt_raw).hexdigest(),
        "autodeploy_run_id": AUTO_RUN_ID,
        "autodeploy_run_attempt": AUTO_RUN_ATTEMPT,
        "release_artifact_id": str(RELEASE_ARTIFACT_ID),
        "release_artifact_digest": RELEASE_ARTIFACT_DIGEST,
        "release_archive_sha256": str(host["archive_sha256"]),
        "release_json_sha256": str(host["release_json_sha256"]),
        "actual_receipt_artifact_id": str(ACTUAL_RECEIPT_ARTIFACT_ID),
        "actual_receipt_artifact_digest": ACTUAL_RECEIPT_ARTIFACT_DIGEST,
        "actual_receipt_sha256": hashlib.sha256(receipt_raw).hexdigest(),
        "host_tools_sha": HOST_TOOLS_SHA,
        "host_tools_handoff_artifact_id": str(HOST_TOOLS_HANDOFF_ARTIFACT_ID),
        "host_tools_handoff_artifact_digest": HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        "host_readonly_output_sha256": host_readonly_output_sha256,
    }


def _verify_current_artifact(args: argparse.Namespace, consumer: Mapping[str, str],
                             env: Mapping[str, str]) -> None:
    artifact_digest = _api_sha256_digest(args.artifact_digest)
    env_artifact_digest = _api_sha256_digest(env.get("INCIDENT_PROOF_ARTIFACT_DIGEST"))
    if (str(args.artifact_id) != env.get("INCIDENT_PROOF_ARTIFACT_ID")
            or artifact_digest != env_artifact_digest):
        raise IncidentBaselineError("proof_artifact_input_binding_invalid")
    api = _api(env)
    _validate_current_run(api, consumer, env)
    jobs = _jobs(api, consumer["deploy_run_id"], consumer["deploy_run_attempt"], consumer["target_sha"])
    matching = [job for job in jobs if job.get("name") == "Verify immutable production host capabilities"]
    if len(matching) != 1:
        raise IncidentBaselineError("proof_producer_job_missing")
    producer = matching[0]
    if (producer.get("status") != "completed" or producer.get("conclusion") != "success"
            or producer.get("run_id") != int(consumer["deploy_run_id"])
            or producer.get("head_sha") != consumer["target_sha"]):
        raise IncidentBaselineError("proof_producer_job_invalid")
    if ("run_attempt" in producer and producer.get("run_attempt") != int(consumer["deploy_run_attempt"])):
        raise IncidentBaselineError("proof_producer_attempt_invalid")
    names = [
        "Verify exact incident deployment on the live host",
        "Create exact incident baseline input proof",
        "Publish exact incident baseline input proof",
    ]
    steps = producer.get("steps")
    if not isinstance(steps, list):
        raise IncidentBaselineError("proof_producer_steps_invalid")
    positions: list[int] = []
    for wanted in names:
        found = [(index, row) for index, row in enumerate(steps)
                 if isinstance(row, dict) and row.get("name") == wanted]
        if (len(found) != 1 or found[0][1].get("status") != "completed"
                or found[0][1].get("conclusion") != "success"):
            raise IncidentBaselineError("proof_producer_step_invalid")
        positions.append(found[0][0])
    if positions != sorted(positions) or len(set(positions)) != len(positions):
        raise IncidentBaselineError("proof_producer_step_order_invalid")
    artifact = _artifact(
        api, run_id=consumer["deploy_run_id"], artifact_id=args.artifact_id,
        name=f"platform-incident-active-baseline-{consumer['deploy_run_id']}-{consumer['deploy_run_attempt']}",
        digest=artifact_digest, max_size=MAX_SMALL_ARTIFACT_BYTES,
        source_sha=consumer["target_sha"],
    )
    zip_bytes = _artifact_bytes(api, consumer["deploy_run_id"], artifact)
    proof_raw = _single_zip_member(zip_bytes, expected_name=PROOF_MEMBER, max_member_bytes=MAX_PROOF_BYTES)
    try:
        value = json.loads(proof_raw.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError):
        raise IncidentBaselineError("proof_artifact_json_invalid") from None
    if proof_raw != _canonical(value):
        raise IncidentBaselineError("proof_artifact_not_canonical")
    validate_proof(value, consumer)
    _atomic_private_write(args.output_proof, proof_raw)


def _verify_f39_current_artifact(args: argparse.Namespace, consumer: Mapping[str, str],
                                 env: Mapping[str, str]) -> None:
    artifact_digest = _api_sha256_digest(args.artifact_digest)
    env_artifact_digest = _api_sha256_digest(env.get("F39_BASELINE_PROOF_ARTIFACT_DIGEST"))
    if (str(args.artifact_id) != env.get("F39_BASELINE_PROOF_ARTIFACT_ID")
            or artifact_digest != env_artifact_digest):
        raise IncidentBaselineError("f39_proof_artifact_input_binding_invalid")
    api = _api(env)
    _validate_current_run(api, consumer, env)
    jobs = _jobs(api, consumer["deploy_run_id"], consumer["deploy_run_attempt"], consumer["target_sha"])
    matching = [job for job in jobs if job.get("name") == "Verify immutable production host capabilities"]
    if len(matching) != 1:
        raise IncidentBaselineError("f39_proof_producer_job_missing")
    producer = matching[0]
    if (producer.get("status") != "completed" or producer.get("conclusion") != "success"
            or producer.get("run_id") != int(consumer["deploy_run_id"])
            or producer.get("head_sha") != consumer["target_sha"]):
        raise IncidentBaselineError("f39_proof_producer_job_invalid")
    if ("run_attempt" in producer
            and producer.get("run_attempt") != int(consumer["deploy_run_attempt"])):
        raise IncidentBaselineError("f39_proof_producer_attempt_invalid")
    names = [
        "Verify exact recovered f39 baseline on the live host",
        "Create exact f39 baseline input proof",
        "Publish exact f39 baseline input proof",
    ]
    steps = producer.get("steps")
    if not isinstance(steps, list):
        raise IncidentBaselineError("f39_proof_producer_steps_invalid")
    positions: list[int] = []
    for wanted in names:
        found = [(index, row) for index, row in enumerate(steps)
                 if isinstance(row, dict) and row.get("name") == wanted]
        if (len(found) != 1 or found[0][1].get("status") != "completed"
                or found[0][1].get("conclusion") != "success"):
            raise IncidentBaselineError("f39_proof_producer_step_invalid")
        positions.append(found[0][0])
    if positions != sorted(positions) or len(set(positions)) != len(positions):
        raise IncidentBaselineError("f39_proof_producer_step_order_invalid")
    artifact = _artifact_named(
        api, run_id=consumer["deploy_run_id"], artifact_id=args.artifact_id,
        name=f"platform-incident-active-baseline-f39-{consumer['deploy_run_id']}-{consumer['deploy_run_attempt']}",
        digest=artifact_digest, max_size=MAX_SMALL_ARTIFACT_BYTES,
        source_sha=consumer["target_sha"],
    )
    zip_bytes = _artifact_bytes(api, consumer["deploy_run_id"], artifact)
    proof_raw = _single_zip_member(zip_bytes, expected_name=F39_PROOF_MEMBER, max_member_bytes=MAX_PROOF_BYTES)
    proof = _parse_canonical_document(proof_raw, "f39_proof_artifact_json_invalid")
    validate_f39_proof(proof, consumer)
    _atomic_private_write(args.output_proof, proof_raw)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    common = (
        ("--consumer-target-sha", "consumer_target_sha"),
        ("--consumer-run-id", "consumer_run_id"),
        ("--consumer-run-attempt", "consumer_run_attempt"),
        ("--consumer-security-run-id", "consumer_security_run_id"),
        ("--consumer-security-run-attempt", "consumer_security_run_attempt"),
        ("--consumer-autodeploy-run-id", "consumer_autodeploy_run_id"),
        ("--consumer-autodeploy-run-attempt", "consumer_autodeploy_run_attempt"),
        ("--host-tools-sha", "host_tools_sha"),
    )
    for name in ("create-proof", "verify-proof-artifact", "create-f39-proof", "verify-f39-proof-artifact"):
        child = sub.add_parser(name)
        for flag, dest in common:
            child.add_argument(flag, dest=dest, required=True)
    create = sub.choices["create-proof"]
    create.add_argument("--host-proof-path", required=True, type=Path)
    create.add_argument("--output", required=True, type=Path)
    verify = sub.choices["verify-proof-artifact"]
    verify.add_argument("--artifact-id", required=True, type=int)
    verify.add_argument("--artifact-digest", required=True)
    verify.add_argument("--output-proof", required=True, type=Path)
    create_f39 = sub.choices["create-f39-proof"]
    create_f39.add_argument("--host-proof-path", required=True, type=Path)
    create_f39.add_argument("--output", required=True, type=Path)
    verify_f39 = sub.choices["verify-f39-proof-artifact"]
    verify_f39.add_argument("--artifact-id", required=True, type=int)
    verify_f39.add_argument("--artifact-digest", required=True)
    verify_f39.add_argument("--output-proof", required=True, type=Path)
    return parser


def _atomic_private_write(path: Path, raw: bytes) -> None:
    parent = path.parent
    try:
        info = parent.lstat()
    except OSError:
        raise IncidentBaselineError("proof_output_directory_missing") from None
    if (not stat.S_ISDIR(info.st_mode) or parent.is_symlink() or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or path.exists() or path.is_symlink()):
        raise IncidentBaselineError("proof_output_path_invalid")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    finally:
        os.close(descriptor)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    env = os.environ
    try:
        is_f39 = args.command in {"create-f39-proof", "verify-f39-proof-artifact"}
        consumer = validate_f39_consumer_binding(args, env) if is_f39 else validate_consumer_binding(args, env)
        if args.host_tools_sha != HOST_TOOLS_SHA:
            raise IncidentBaselineError("host_tools_generation_invalid")
        if args.command == "create-proof":
            host, host_raw = _read_closed_json(args.host_proof_path, max_bytes=16_384)
            if host_raw != _canonical(host):
                raise IncidentBaselineError("host_proof_not_canonical")
            host = validate_host_readonly_proof(host, host_tools_sha=args.host_tools_sha)
            active_raw = env.get("ACTIVE_BASELINE_JSON", "")
            if not active_raw or len(active_raw) > 4096:
                raise IncidentBaselineError("active_baseline_json_invalid")
            try:
                active = json.loads(active_raw, object_pairs_hook=_unique_object)
            except (UnicodeError, json.JSONDecodeError):
                raise IncidentBaselineError("active_baseline_json_invalid") from None
            validate_active_baseline(active, host)
            incident = authenticate_incident_and_build_fields(
                env, host, hashlib.sha256(host_raw).hexdigest(),
            )
            proof = validate_proof(build_proof(consumer, incident), consumer)
            encoded = _canonical(proof)
            if len(encoded) > MAX_PROOF_BYTES:
                raise IncidentBaselineError("proof_oversized")
            _atomic_private_write(args.output, encoded)
        elif args.command == "verify-proof-artifact":
            _verify_current_artifact(args, consumer, env)
        elif args.command == "create-f39-proof":
            host, host_raw = _read_closed_json(args.host_proof_path, max_bytes=16_384)
            if host_raw != _canonical(host):
                raise IncidentBaselineError("f39_host_proof_not_canonical")
            host = validate_f39_host_readonly_proof(host, host_tools_sha=args.host_tools_sha)
            active_raw = env.get("ACTIVE_BASELINE_JSON", "")
            if not active_raw or len(active_raw) > 4096:
                raise IncidentBaselineError("f39_active_baseline_json_invalid")
            try:
                active = json.loads(active_raw, object_pairs_hook=_unique_object)
            except (UnicodeError, json.JSONDecodeError):
                raise IncidentBaselineError("f39_active_baseline_json_invalid") from None
            validate_f39_active_baseline(active, host)
            incident = authenticate_f39_incident_and_build_fields(
                env, host, hashlib.sha256(host_raw).hexdigest(),
            )
            proof = validate_f39_proof(build_f39_proof(consumer, incident), consumer)
            encoded = _canonical(proof)
            if len(encoded) > MAX_PROOF_BYTES:
                raise IncidentBaselineError("f39_proof_oversized")
            _atomic_private_write(args.output, encoded)
        else:
            _verify_f39_current_artifact(args, consumer, env)
        print("f39 incident baseline proof authenticated" if is_f39 else "incident baseline proof authenticated")
        return 0
    except (IncidentBaselineError, BackupProofError, ReceiptError, OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile):
        print("f39 incident baseline proof refused: exact_binding" if args.command in {"create-f39-proof", "verify-f39-proof-artifact"}
              else "incident baseline proof refused: exact_binding", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
