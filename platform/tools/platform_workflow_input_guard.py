#!/usr/bin/env python3
"""Validate and serialize workflow values crossing the production SSH boundary.

Production workflow entry points accept values from ``workflow_dispatch``.
This module is intentionally dependency-free so the runner's system Python and
the production system Python can apply the same closed-world parser.  It never
prints a rejected value: callers receive only a stable error class.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Any, Mapping


MAX_INPUT_BYTES = 64 * 1024
MAX_CPU_DIAGNOSTIC_INPUT_BYTES = 64 * 1024
MAX_CONTROL_EMAIL_STDIN_BYTES = 1_024
MAX_EMAIL_LENGTH = 254
MAX_EMAIL_LOCAL_LENGTH = 64
MAX_EMAIL_DOMAIN_LENGTH = 253
MAX_LIVE_MARKER_LENGTH = 63
EXPECTED_ORIGIN = "https://old-sparky.com"
EXTERNAL_CONFIRMATION = "RUN-PRODUCTION-EXTERNAL-LOAD"
TIMEOUT_DIAGNOSTICS_CONFIRMATION = "RUN-PRODUCTION-TIMEOUT-DIAGNOSTICS"
CPU_DIAGNOSTIC_CONFIRMATION = "RUN-PRODUCTION-CPU-DIAGNOSTIC"
SSR_CAPACITY_CONFIRMATION = "RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC"
DELETE_CONFIRMATION = "DELETE-PRODUCTION-RETAINED-LOAD"
CONFIRMATION_PHRASES = frozenset(
    {
        EXTERNAL_CONFIRMATION,
        TIMEOUT_DIAGNOSTICS_CONFIRMATION,
        CPU_DIAGNOSTIC_CONFIRMATION,
        SSR_CAPACITY_CONFIRMATION,
        DELETE_CONFIRMATION,
        "RUN-LIVE-USER-QA",
        "RUN-PRODUCTION-PROFILE-REVIEW",
        "RECOVER-PENDING-RELEASE",
        "RECOVER-DEADLOCK-WEB",
        "APPLY-PRODUCTION-STORAGE-MAINTENANCE",
    }
)
DEPLOY_MODES = frozenset({"preflight", "deploy"})
RUNTIME_PROFILE_SWITCH_CONFIRMATION = "SWITCH-PRODUCTION-READ-ADMISSION"
RUNTIME_PROFILE_SWITCH_PROFILES = frozenset({
    "authenticated-read-admission-24x8",
    "authenticated-read-admission-24x8-native",
})
DEPLOY_RUNTIME_PROFILES = frozenset(
    {
        "baseline",
        "ready-vote-static-4",
        "ready-vote-static-6",
        "ready-vote-static-8",
        "ready-vote-cprofile",
        "ready-vote-static-12",
        "ready-vote-static-16",
        "ready-vote-adaptive-v2",
        "api-3x16",
        "api-1x48",
        "read-mix-cprofile",
        "authenticated-read-admission-32",
        "authenticated-read-admission-24x8",
        "authenticated-read-admission-24x8-native",
        "pool-pre-ping-off",
        "web-ssr-diagnostics",
        "web-ssr-native-transport",
        "web-ssr-workers-2",
        "uvicorn-classic",
        "uvicorn-optimized",
        "api-pool-12",
        "api-pool-16",
        "api-pool-20",
        "api-pool-24",
    }
)

# Keep the workflow identity intentionally narrower than the full RFC mailbox
# grammar.  In particular, shell punctuation, whitespace and option-like
# prefixes are not accepted at this trust boundary.
EMAIL_LOCAL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._%+\-]{0,62}[A-Za-z0-9])?$")
EMAIL_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?$")
LIVE_MARKER_RE = re.compile(r"^liveqa-[a-z0-9-]{6,56}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RUN_ID_RE = re.compile(r"^[1-9][0-9]{0,31}$")
POSITIVE_INTEGER_RE = re.compile(r"^[1-9][0-9]*$")
UTC_TIMESTAMP_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
)
DEPLOY_RELEASE_SLUG_RE = re.compile(
    r"^gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}$"
)
ARCHIVE_ORIGIN_KEYS = frozenset({
    "source_sha", "release_slug", "release_json_sha256", "artifact_sha256",
    "outer_artifact_id", "outer_artifact_digest", "run_id", "run_attempt",
})
CANDIDATE_GATE_KEYS = frozenset({
    "schema_version", "receipt", "receipt_sha256", "receipt_artifact_id",
    "receipt_artifact_digest", "workflow_run_id", "workflow_run_attempt",
    "archive_origin",
})
BASELINE_COMPATIBILITY_KEYS = frozenset({
    "schema_version", "kind", "status", "baseline", "candidate", "alembic", "checks",
})
BASELINE_COMPATIBILITY_IDENTITY_KEYS = frozenset({
    "source_sha", "release_slug", "artifact_sha256", "release_json_sha256",
    "outer_artifact_id", "outer_artifact_digest", "run_id", "run_attempt",
})
BASELINE_COMPATIBILITY_ALEMBIC_KEYS = frozenset({
    "baseline_head", "candidate_head", "baseline_revisions_sha256",
    "candidate_revisions_sha256", "revision_count",
})
BASELINE_COMPATIBILITY_CHECKS = {
    "authenticated_archive_metadata": "passed",
    "release_manifest_identity": "passed",
    "single_alembic_head": "passed",
    "exact_revision_inventory": "passed",
}
CANDIDATE_RECEIPT_KEYS = frozenset({
    "schema_version", "kind", "status", "source_sha", "release_slug",
    "artifact_sha256", "outer_artifact_id", "outer_artifact_digest",
    "workflow_run_id", "workflow_run_attempt", "classifier_run_id",
    "classifier_run_attempt", "security_provenance_digest",
    "baseline_runtime_proof_digest", "public_source_id",
    "public_fixture_manifest_sha256", "journey_report_sha256",
    "cleanup_receipt_sha256", "journeys", "test_counts", "checks",
})
ARTIFACT_REMOTE_DIR_RE = re.compile(
    r"^/tmp/old-sparky-platform-artifact-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}$"
)
HOST_TOOLS_ARTIFACT_NAME_RE = re.compile(
    r"^platform-host-tools-bundle-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}$"
)
HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
CPU_DIAGNOSTIC_RUN_RE = re.compile(r"^[0-9a-f]{32}$")
CPU_DIAGNOSTIC_WORKLOAD = "authenticated_workspace_read_pair_v1"
SSR_CAPACITY_DIAGNOSTIC_WORKLOAD = "authenticated_workspace_read_capacity_v1"
SSR_HTML_CAPACITY_DIAGNOSTIC_WORKLOAD = "authenticated_html_ssr_capacity_v1"
SSR_HTML_COMPOSITE_DIAGNOSTIC_WORKLOAD = (
    "authenticated_html_ssr_capacity_120s_plus_cpu_profile_20s_v1"
)
SSR_HTML_CAPACITY_120S_WORKLOAD = "authenticated_html_ssr_capacity_120s_v1"
SSR_HTML_CPU_PROFILE_20S_WORKLOAD = "authenticated_html_ssr_cpu_profile_20s_v1"
CPU_DIAGNOSTIC_OFF_WINDOW_MS = 20_000
CPU_DIAGNOSTIC_GAP_WINDOW_MS = 5_000
CPU_DIAGNOSTIC_ON_WINDOW_MS_BY_WORKLOAD = {
    CPU_DIAGNOSTIC_WORKLOAD: 20_000,
    SSR_CAPACITY_DIAGNOSTIC_WORKLOAD: 20_000,
    SSR_HTML_CAPACITY_DIAGNOSTIC_WORKLOAD: 20_000,
    SSR_HTML_CAPACITY_120S_WORKLOAD: 120_000,
    SSR_HTML_CPU_PROFILE_20S_WORKLOAD: 20_000,
}
SSR_CAPACITY_MEMORY_WATCH_WORKLOADS = frozenset(
    {
        SSR_CAPACITY_DIAGNOSTIC_WORKLOAD,
        SSR_HTML_CAPACITY_DIAGNOSTIC_WORKLOAD,
        SSR_HTML_CAPACITY_120S_WORKLOAD,
        SSR_HTML_CPU_PROFILE_20S_WORKLOAD,
    }
)
HOST_TOOLS_SIGNER_WORKFLOW = (
    "StrayForest/old_sparky/.github/workflows/platform-production-deploy.yml"
)


class WorkflowInputError(ValueError):
    """A deliberately detail-free input validation failure."""


def _invalid() -> WorkflowInputError:
    return WorkflowInputError("workflow input is invalid")


class _WorkflowInputArgumentParser(argparse.ArgumentParser):
    """Reject malformed CLI syntax without echoing attacker-controlled text."""

    def error(self, _message: str) -> None:
        raise _invalid()


def validate_control_email(value: object) -> str:
    """Return the canonical lower-case control email or raise safely.

    No whitespace trimming is performed: invisible leading/trailing characters
    must fail rather than changing the account identity that cleanup protects.
    """

    if not isinstance(value, str) or not value.isascii():
        raise _invalid()
    if not 3 <= len(value) <= MAX_EMAIL_LENGTH or value != value.strip():
        raise _invalid()
    if any(ord(character) < 0x21 or ord(character) == 0x7F for character in value):
        raise _invalid()
    if value.count("@") != 1:
        raise _invalid()
    local, domain = value.split("@", 1)
    if not 1 <= len(local) <= MAX_EMAIL_LOCAL_LENGTH:
        raise _invalid()
    if not 1 <= len(domain) <= MAX_EMAIL_DOMAIN_LENGTH or "." not in domain:
        raise _invalid()
    if EMAIL_LOCAL_RE.fullmatch(local) is None:
        raise _invalid()
    labels = domain.split(".")
    if any(EMAIL_DOMAIN_LABEL_RE.fullmatch(label) is None for label in labels):
        raise _invalid()
    canonical = value.lower()
    if len(canonical) > MAX_EMAIL_LENGTH:
        raise _invalid()
    return canonical


def validate_live_marker(value: object, *, allow_empty: bool = False) -> str:
    """Return a lower-case live marker, preserving the empty false-mode value."""

    if not isinstance(value, str) or not value.isascii():
        raise _invalid()
    if allow_empty and value == "":
        return ""
    if len(value) > MAX_LIVE_MARKER_LENGTH or value != value.strip():
        raise _invalid()
    if LIVE_MARKER_RE.fullmatch(value) is None:
        raise _invalid()
    return value


def validate_confirmation(value: object, expected: object) -> str:
    """Require one exact, bounded ASCII operator confirmation token.

    Workflows pass the expected token as a fixed literal.  Keeping the
    comparison here means dispatch inputs do not acquire a second, subtly
    different shell grammar in individual workflows.
    """

    if (
        not isinstance(value, str)
        or not isinstance(expected, str)
        or not value.isascii()
        or not expected.isascii()
        or expected not in CONFIRMATION_PHRASES
        or value != expected
        or value != value.strip()
        or any(ord(character) < 0x21 or ord(character) == 0x7F for character in value)
    ):
        raise _invalid()
    return value


def validate_target_sha(value: object) -> str:
    """Require one lower-case, full-length Git commit SHA."""

    if not isinstance(value, str) or SHA_RE.fullmatch(value) is None:
        raise _invalid()
    return value


def validate_run_id(value: object) -> str:
    """Require one bounded decimal GitHub run identifier."""

    return _validate_run_id(value)


def validate_bounded_integer(value: object, *, minimum: int, maximum: int) -> str:
    """Require one decimal integer in the caller's closed range."""

    if (
        type(minimum) is not int
        or type(maximum) is not int
        or minimum < 0
        or maximum < minimum
    ):
        raise _invalid()
    if not isinstance(value, str) or POSITIVE_INTEGER_RE.fullmatch(value) is None:
        raise _invalid()
    try:
        number = int(value, 10)
    except ValueError as exc:  # pragma: no cover - regex already excludes this.
        raise _invalid() from exc
    if number < minimum or number > maximum:
        raise _invalid()
    return value


def validate_utc_timestamp(value: object) -> str:
    """Require an RFC3339 UTC timestamp with second precision.

    Calendar and ordering checks remain with the workflow's existing date
    arithmetic.  This validator owns only the shell-safe, fixed-width input
    grammar so control characters and command syntax cannot reach that code.
    """

    if not isinstance(value, str) or UTC_TIMESTAMP_RE.fullmatch(value) is None:
        raise _invalid()
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise _invalid() from exc
    return value


def _require_string(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise _invalid()
    return value


def _require_mapping(payload: object) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise _invalid()
    return payload


def _require_exact_keys(payload: Mapping[str, Any], keys: set[str]) -> None:
    if set(payload) != keys:
        raise _invalid()


def _validate_run_id(value: object) -> str:
    if not isinstance(value, str) or RUN_ID_RE.fullmatch(value) is None:
        raise _invalid()
    return value


def _validate_positive_integer(value: object, *, maximum: int) -> str:
    if not isinstance(value, str) or POSITIVE_INTEGER_RE.fullmatch(value) is None:
        raise _invalid()
    try:
        number = int(value, 10)
    except ValueError as exc:  # pragma: no cover - regex already excludes this.
        raise _invalid() from exc
    if number > maximum:
        raise _invalid()
    return value


def _validate_schema(value: object) -> None:
    # JSON handoffs emitted by this module use the string form so every
    # serialized field has one bounded representation.  Accept only that
    # representation or the integer form used by direct callers; booleans are
    # deliberately not interchangeable with schema version 1.
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, str))
        or (isinstance(value, int) and value != 1)
        or (isinstance(value, str) and value != "1")
    ):
        raise _invalid()


def _validate_source_binding_payload(value: object) -> dict[str, Any]:
    """Validate the closed authenticated binding used only by schema 2."""

    payload = _require_mapping(value)
    keys = {
        "schema",
        "binding_mode",
        "runner_sha",
        "app_target_sha",
        "baseline_identity",
        "receipt_document_sha256",
        "receipt_artifact_id",
        "receipt_artifact_name",
        "receipt_artifact_digest",
        "receipt_archive_sha256",
        "cumulative_manifest_sha256",
        "source_security_run_id",
        "source_security_run_attempt",
        "autodeploy_run_id",
        "autodeploy_run_attempt",
        "production_deploy_run_id",
        "production_deploy_run_attempt",
    }
    _require_exact_keys(payload, keys)
    if type(payload.get("schema")) is not int or payload["schema"] != 1:
        raise _invalid()
    runner_sha = _require_string(payload, "runner_sha")
    app_target_sha = _require_string(payload, "app_target_sha")
    if (
        SHA_RE.fullmatch(runner_sha) is None
        or SHA_RE.fullmatch(app_target_sha) is None
        or runner_sha == app_target_sha
        or payload.get("binding_mode") != "verified-noop"
    ):
        raise _invalid()
    baseline = validate_release_baseline_payload(payload.get("baseline_identity"))
    if baseline["source_sha"] != app_target_sha:
        raise _invalid()
    for field in (
        "receipt_document_sha256",
        "receipt_archive_sha256",
        "cumulative_manifest_sha256",
    ):
        if HEX_DIGEST_RE.fullmatch(_require_string(payload, field)) is None:
            raise _invalid()
    artifact_id = _validate_run_id(payload.get("receipt_artifact_id"))
    deploy_id = _validate_run_id(payload.get("production_deploy_run_id"))
    deploy_attempt = _validate_run_id(payload.get("production_deploy_run_attempt"))
    artifact_name = _require_string(payload, "receipt_artifact_name")
    if artifact_name != f"platform-production-noop-source-receipt-{deploy_id}-{deploy_attempt}":
        raise _invalid()
    artifact_digest = _require_string(payload, "receipt_artifact_digest")
    if not artifact_digest.startswith("sha256:") or HEX_DIGEST_RE.fullmatch(
        artifact_digest.removeprefix("sha256:")
    ) is None:
        raise _invalid()
    if artifact_digest.removeprefix("sha256:") != payload["receipt_archive_sha256"]:
        raise _invalid()
    return {
        "schema": 1,
        "binding_mode": "verified-noop",
        "runner_sha": runner_sha,
        "app_target_sha": app_target_sha,
        "baseline_identity": baseline,
        "receipt_document_sha256": payload["receipt_document_sha256"],
        "receipt_artifact_id": artifact_id,
        "receipt_artifact_name": artifact_name,
        "receipt_artifact_digest": artifact_digest,
        "receipt_archive_sha256": payload["receipt_archive_sha256"],
        "cumulative_manifest_sha256": payload["cumulative_manifest_sha256"],
        "source_security_run_id": _validate_run_id(payload.get("source_security_run_id")),
        "source_security_run_attempt": _validate_run_id(payload.get("source_security_run_attempt")),
        "autodeploy_run_id": _validate_run_id(payload.get("autodeploy_run_id")),
        "autodeploy_run_attempt": _validate_run_id(payload.get("autodeploy_run_attempt")),
        "production_deploy_run_id": deploy_id,
        "production_deploy_run_attempt": deploy_attempt,
    }


def _validate_source_binding_schema(payload: Mapping[str, Any]) -> tuple[int, dict[str, Any] | None]:
    """Accept the legacy schema1 shape or schema2 with one binding object."""

    value = payload.get("schema")
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise _invalid()
    if value == 1 or value == "1":
        if "source_binding" in payload:
            raise _invalid()
        return 1, None
    if value == 2 or value == "2":
        if "source_binding" not in payload:
            raise _invalid()
        return 2, _validate_source_binding_payload(payload.get("source_binding"))
    raise _invalid()


def validate_external_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the complete external-load dispatch object."""

    payload = _require_mapping(payload)
    base_keys = {
        "schema",
        "confirmation",
        "target_sha",
        "control_email",
        "setup_concurrency",
        "run_id",
        "profile",
        "tournament_count",
        "users_per_tournament",
        "timeout_diagnostics",
    }
    schema, source_binding = _validate_source_binding_schema(payload)
    fixture_kind = payload.get("fixture_kind", "external_load")
    if not isinstance(fixture_kind, str):
        raise _invalid()
    keys = base_keys | {"fixture_kind"}
    if fixture_kind == "ssr_capacity_diagnostic_v1":
        keys.add("ssr_capacity_concurrency")
    elif fixture_kind == "ssr_html_capacity_diagnostic_v1":
        keys.update({"ssr_capacity_concurrency", "ssr_capacity_workload"})
    elif fixture_kind == "ssr_html_capacity_composite_diagnostic_v1":
        keys.update({"ssr_capacity_concurrency", "ssr_capacity_workload"})
    if schema == 2:
        keys.add("source_binding")
    if "fixture_schedule" in payload:
        keys.add("fixture_schedule")
    if set(payload) != keys and set(payload) != keys - {"fixture_kind"}:
        _require_exact_keys(payload, keys)
    confirmation = _require_string(payload, "confirmation")
    target_sha = _require_string(payload, "target_sha")
    control_email = validate_control_email(payload.get("control_email"))
    setup_concurrency = _validate_positive_integer(
        payload.get("setup_concurrency"), maximum=256
    )
    run_id = _validate_run_id(payload.get("run_id"))
    profile = _require_string(payload, "profile")
    if profile != "external-vote":
        raise _invalid()
    tournament_count = _validate_positive_integer(
        payload.get("tournament_count"), maximum=40
    )
    users_per_tournament = _validate_positive_integer(
        payload.get("users_per_tournament"), maximum=500
    )
    if int(users_per_tournament, 10) < 14:
        raise _invalid()
    timeout_diagnostics = _require_string(payload, "timeout_diagnostics")
    if timeout_diagnostics not in {"true", "false"}:
        raise _invalid()
    if fixture_kind not in {
        "external_load", "cpu_diagnostic_only_v1", "ssr_capacity_diagnostic_v1",
        "ssr_html_capacity_diagnostic_v1", "ssr_html_capacity_composite_diagnostic_v1",
    }:
        raise _invalid()
    fixture_schedule = payload.get("fixture_schedule")
    if "fixture_schedule" in payload and (
        fixture_schedule != "read-mix-concurrency-ramp-v1"
        or fixture_kind != "external_load"
        or timeout_diagnostics != "false"
        or tournament_count != "40"
        or users_per_tournament != "500"
        or confirmation != EXTERNAL_CONFIRMATION
    ):
        raise _invalid()
    if fixture_kind in {
        "cpu_diagnostic_only_v1", "ssr_capacity_diagnostic_v1",
        "ssr_html_capacity_diagnostic_v1", "ssr_html_capacity_composite_diagnostic_v1",
    }:
        expected_confirmation = (
            CPU_DIAGNOSTIC_CONFIRMATION if fixture_kind == "cpu_diagnostic_only_v1"
            else SSR_CAPACITY_CONFIRMATION
        )
        if (
            confirmation != expected_confirmation
            or timeout_diagnostics != "false"
            or tournament_count != "1"
            or users_per_tournament != "14"
        ):
            raise _invalid()
    if fixture_kind in {
        "ssr_capacity_diagnostic_v1", "ssr_html_capacity_diagnostic_v1",
        "ssr_html_capacity_composite_diagnostic_v1",
    }:
        concurrency = _require_string(payload, "ssr_capacity_concurrency")
        presets = (
            {"8", "16"} if fixture_kind == "ssr_capacity_diagnostic_v1"
            else {"32"} if fixture_kind == "ssr_html_capacity_composite_diagnostic_v1"
            else {"8", "16", "32", "64"}
        )
        if concurrency not in presets:
            raise _invalid()
        expected_workload = (
            SSR_HTML_COMPOSITE_DIAGNOSTIC_WORKLOAD
            if fixture_kind == "ssr_html_capacity_composite_diagnostic_v1"
            else SSR_HTML_CAPACITY_DIAGNOSTIC_WORKLOAD
        )
        if fixture_kind in {
            "ssr_html_capacity_diagnostic_v1", "ssr_html_capacity_composite_diagnostic_v1",
        } and _require_string(payload, "ssr_capacity_workload") != expected_workload:
            raise _invalid()
    elif "ssr_capacity_concurrency" in payload:
        raise _invalid()
    elif fixture_kind == "external_load":
        if timeout_diagnostics == "true":
            if confirmation != TIMEOUT_DIAGNOSTICS_CONFIRMATION:
                raise _invalid()
        elif confirmation != EXTERNAL_CONFIRMATION:
            raise _invalid()
    if SHA_RE.fullmatch(target_sha) is None:
        raise _invalid()
    if source_binding is not None and source_binding.get("runner_sha") != target_sha:
        raise _invalid()
    result: dict[str, Any] = {
        "schema": str(schema),
        "confirmation": confirmation,
        "target_sha": target_sha,
        "control_email": control_email,
        "setup_concurrency": setup_concurrency,
        "run_id": run_id,
        "profile": profile,
        "tournament_count": tournament_count,
        "users_per_tournament": users_per_tournament,
        "timeout_diagnostics": timeout_diagnostics,
    }
    if "fixture_kind" in payload:
        result["fixture_kind"] = fixture_kind
    if "fixture_schedule" in payload:
        result["fixture_schedule"] = fixture_schedule
    if fixture_kind in {
        "ssr_capacity_diagnostic_v1", "ssr_html_capacity_diagnostic_v1",
        "ssr_html_capacity_composite_diagnostic_v1",
    }:
        result["ssr_capacity_concurrency"] = concurrency
    if fixture_kind == "ssr_html_capacity_diagnostic_v1":
        result["ssr_capacity_workload"] = SSR_HTML_CAPACITY_DIAGNOSTIC_WORKLOAD
    if fixture_kind == "ssr_html_capacity_composite_diagnostic_v1":
        result["ssr_capacity_workload"] = SSR_HTML_COMPOSITE_DIAGNOSTIC_WORKLOAD
    if source_binding is not None:
        result["source_binding"] = source_binding
    return result


def validate_cpu_diagnostic_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the one fixed, zero-credit profiler-plan request."""

    payload = _require_mapping(payload)
    operation = _require_string(payload, "operation")
    if operation == "cleanup":
        base = {"schema", "operation", "run_id"}
        fields = set(payload)
        correlation_fields = {"client_request_ids", "client_cohort_counts"}
        extended_fields = correlation_fields | {"client_failure_targets"}
        if fields not in (base, base | correlation_fields, base | extended_fields):
            _require_exact_keys(payload, base)
        if type(payload.get("schema")) is not int or payload["schema"] != 1:
            raise _invalid()
        run_id = payload.get("run_id")
        if not isinstance(run_id, str) or CPU_DIAGNOSTIC_RUN_RE.fullmatch(run_id) is None:
            raise _invalid()
        output = {"schema": 1, "operation": "cleanup", "run_id": run_id}
        if "client_request_ids" in payload:
            request_ids = payload.get("client_request_ids")
            if (not isinstance(request_ids, list) or len(request_ids) > 1_000
                    or any(not isinstance(item, str)
                           or re.fullmatch(r"[0-9a-f]{32}", item) is None
                           for item in request_ids)
                    or len(set(request_ids)) != len(request_ids)
                    or request_ids != sorted(request_ids)):
                raise _invalid()
            output["client_request_ids"] = list(request_ids)
            counts = payload.get("client_cohort_counts")
            expected_counts = {
                "submitted_html_count", "valid_response_id_count",
                "missing_response_id_count", "duplicate_response_id_count",
                "malformed_response_id_count", "eligible_response_id_count",
                "retained_sample_count", "sample_scheme", "sample_cap_truncated",
            }
            if (not isinstance(counts, Mapping) or set(counts) != expected_counts
                    or any(type(counts[key]) is not int or counts[key] < 0
                           or counts[key] > 100_000 for key in expected_counts - {
                               "sample_scheme", "sample_cap_truncated",
                           })
                    or counts.get("sample_scheme") != "sha256-runid-requestid-1of8-v1"
                    or type(counts.get("sample_cap_truncated")) is not bool
                    or sum(counts[key] for key in {
                        "valid_response_id_count", "missing_response_id_count",
                        "duplicate_response_id_count", "malformed_response_id_count",
                    })
                    != counts["submitted_html_count"]
                    or counts["eligible_response_id_count"] > counts["valid_response_id_count"]
                    or counts["retained_sample_count"] != len(request_ids)
                    or len(request_ids) != min(counts["eligible_response_id_count"], 1_000)
                    or counts["sample_cap_truncated"] != (counts["eligible_response_id_count"] > 1_000)
                    or any(
                        hashlib.sha256(f"{run_id}:{item}".encode("ascii")).digest()[0] & 7
                        for item in request_ids
                    )):
                raise _invalid()
            output["client_cohort_counts"] = {
                key: counts[key] for key in sorted(expected_counts)
            }
        elif "client_cohort_counts" in payload:
            raise _invalid()
        if "client_failure_targets" in payload:
            targets = payload.get("client_failure_targets")
            if "client_request_ids" not in payload:
                raise _invalid()
            sample_set = set(output.get("client_request_ids", []))
            if (not isinstance(targets, Mapping)
                    or set(targets) != {"failure_count", "records", "records_truncated"}
                    or type(targets.get("failure_count")) is not int
                    or not 0 <= targets["failure_count"] <= 100_000
                    or not isinstance(targets.get("records"), list)
                    or len(targets["records"]) != min(targets["failure_count"], 8)
                    or type(targets.get("records_truncated")) is not bool
                    or targets["records_truncated"] != (targets["failure_count"] > 8)):
                raise _invalid()
            target_ids: set[str] = set()
            for ordinal, item in enumerate(targets["records"], start=1):
                if (not isinstance(item, Mapping)
                        or set(item) != {"ordinal", "phase", "id_status", "window_status", "sample_membership", "request_id"}
                        or type(item.get("ordinal")) is not int or item["ordinal"] != ordinal
                        or any(not isinstance(item.get(key), str) for key in (
                            "phase", "id_status", "window_status", "sample_membership",
                        ))
                        or item.get("phase") not in {"off_probe", "on_worker"}
                        or item.get("id_status") not in {"missing", "malformed", "ambiguous", "valid_unique"}
                        or item.get("window_status") not in {"off_probe", "unknown", "outside_window", "on_window"}
                        or item.get("sample_membership") not in {"regular_sample", "failure_only", "unavailable"}):
                    raise _invalid()
                request_id = item.get("request_id")
                if (item["id_status"] == "valid_unique" and item["phase"] == "on_worker"
                        and item["window_status"] == "on_window"):
                    if (not isinstance(request_id, str)
                            or re.fullmatch(r"[0-9a-f]{32}", request_id) is None
                            or item["sample_membership"] not in {"regular_sample", "failure_only"}
                            or request_id in target_ids
                            or (item["sample_membership"] == "regular_sample") != (request_id in sample_set)):
                        raise _invalid()
                    target_ids.add(request_id)
                elif (request_id is not None or item["sample_membership"] != "unavailable"
                      or (item["phase"] == "off_probe" and item["window_status"] != "off_probe")
                      or (item["phase"] == "on_worker" and item["window_status"] == "off_probe")):
                    raise _invalid()
            if len(sample_set | (target_ids - sample_set)) > 1_008:
                raise _invalid()
            output["client_failure_targets"] = {
                "failure_count": targets["failure_count"],
                "records_truncated": targets["records_truncated"],
                "records": [dict(item) for item in targets["records"]],
            }
        return output
    if operation != "prepare":
        raise _invalid()
    keys = {
        "schema", "operation", "run_id", "source_sha", "workload",
        "off_start_ms", "off_end_ms", "on_start_ms", "on_end_ms",
    }
    _require_exact_keys(payload, keys)
    if type(payload.get("schema")) is not int or payload["schema"] != 1:
        raise _invalid()
    run_id = payload.get("run_id")
    source_sha = payload.get("source_sha")
    if not isinstance(run_id, str) or CPU_DIAGNOSTIC_RUN_RE.fullmatch(run_id) is None:
        raise _invalid()
    if not isinstance(source_sha, str) or SHA_RE.fullmatch(source_sha) is None:
        raise _invalid()
    workload = payload.get("workload")
    if not isinstance(workload, str) or workload not in CPU_DIAGNOSTIC_ON_WINDOW_MS_BY_WORKLOAD:
        raise _invalid()
    times = [payload.get(name) for name in (
        "off_start_ms", "off_end_ms", "on_start_ms", "on_end_ms"
    )]
    if any(type(value) is not int or value <= 0 for value in times):
        raise _invalid()
    off_start, off_end, on_start, on_end = times
    if not (
        off_start < off_end <= on_start < on_end
        and off_end - off_start == CPU_DIAGNOSTIC_OFF_WINDOW_MS
        and on_start - off_end == CPU_DIAGNOSTIC_GAP_WINDOW_MS
        and on_end - on_start == CPU_DIAGNOSTIC_ON_WINDOW_MS_BY_WORKLOAD[workload]
        and on_end - off_start == (
            CPU_DIAGNOSTIC_OFF_WINDOW_MS
            + CPU_DIAGNOSTIC_GAP_WINDOW_MS
            + CPU_DIAGNOSTIC_ON_WINDOW_MS_BY_WORKLOAD[workload]
        )
    ):
        raise _invalid()
    return dict(payload)


def validate_ssr_capacity_memory_watch_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a fixed, read-only workload-bound web-cgroup observer."""

    payload = _require_mapping(payload)
    _require_exact_keys(payload, {
        "schema", "operation", "run_id", "source_sha", "workload",
        "observer_deadline_ms",
    })
    if (type(payload.get("schema")) is not int or payload["schema"] != 1
            or payload.get("operation") != "memory-watch"
            or not isinstance(payload.get("workload"), str)
            or payload.get("workload") not in SSR_CAPACITY_MEMORY_WATCH_WORKLOADS):
        raise _invalid()
    run_id = payload.get("run_id")
    source_sha = payload.get("source_sha")
    observer_deadline_ms = payload.get("observer_deadline_ms")
    if not isinstance(run_id, str) or CPU_DIAGNOSTIC_RUN_RE.fullmatch(run_id) is None:
        raise _invalid()
    if not isinstance(source_sha, str) or SHA_RE.fullmatch(source_sha) is None:
        raise _invalid()
    if type(observer_deadline_ms) is not int or observer_deadline_ms <= 0:
        raise _invalid()
    return dict(payload)


def validate_live_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the complete live-launch dispatch object."""

    payload = _require_mapping(payload)
    schema, source_binding = _validate_source_binding_schema(payload)
    keys = {"schema", "base_url", "provision", "marker", "target_sha"}
    if schema == 2:
        keys.add("source_binding")
    _require_exact_keys(payload, keys)
    base_url = _require_string(payload, "base_url")
    if base_url != EXPECTED_ORIGIN:
        raise _invalid()
    provision = _require_string(payload, "provision")
    if provision not in {"true", "false"}:
        raise _invalid()
    marker = validate_live_marker(payload.get("marker"), allow_empty=provision == "false")
    if provision == "true" and not marker:
        raise _invalid()
    target_sha = _require_string(payload, "target_sha")
    if SHA_RE.fullmatch(target_sha) is None:
        raise _invalid()
    if source_binding is not None and source_binding.get("runner_sha") != target_sha:
        raise _invalid()
    result: dict[str, Any] = {
        "schema": str(schema),
        "base_url": base_url,
        "provision": provision,
        "marker": marker,
        "target_sha": target_sha,
    }
    if source_binding is not None:
        result["source_binding"] = source_binding
    return result


def validate_cleanup_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate values used by exact retained-load cleanup."""

    payload = _require_mapping(payload)
    base_keys = {
        "schema",
        "target_sha",
        "control_email",
        "load_run_id",
        "cleanup_run_id",
    }
    schema, source_binding = _validate_source_binding_schema(payload)
    keys = base_keys if schema == 1 else base_keys | {"source_binding"}
    if "never_started_proof" in payload:
        keys = keys | {"never_started_proof"}
    _require_exact_keys(payload, keys)
    target_sha = _require_string(payload, "target_sha")
    if SHA_RE.fullmatch(target_sha) is None:
        raise _invalid()
    if source_binding is not None and source_binding.get("runner_sha") != target_sha:
        raise _invalid()
    result: dict[str, Any] = {
        "schema": str(schema),
        "target_sha": target_sha,
        "control_email": validate_control_email(payload.get("control_email")),
        "load_run_id": _validate_run_id(payload.get("load_run_id")),
        "cleanup_run_id": _validate_run_id(payload.get("cleanup_run_id")),
    }
    if source_binding is not None:
        result["source_binding"] = source_binding
    if "never_started_proof" in payload:
        result["never_started_proof"] = validate_never_started_cleanup_proof(
            payload.get("never_started_proof"), expected_load_run_id=result["load_run_id"]
        )
    return result


def validate_never_started_cleanup_proof(
    value: object, *, expected_load_run_id: str
) -> dict[str, Any]:
    """Validate the closed API projection for an exact failed-before-fixture run."""

    payload = _require_mapping(value)
    keys = {
        "schema",
        "load_run_id",
        "load_run_attempt",
        "repository",
        "workflow_path",
        "head_branch",
        "head_sha",
        "event",
        "status",
        "conclusion",
        "jobs",
        "finalizer_steps",
    }
    _require_exact_keys(payload, keys)
    if type(payload.get("schema")) is not int or payload["schema"] != 1:
        raise _invalid()
    load_run_id = _validate_run_id(payload.get("load_run_id"))
    if load_run_id != expected_load_run_id:
        raise _invalid()
    load_run_attempt = _validate_run_id(payload.get("load_run_attempt"))
    if int(load_run_attempt) > 2**31 - 1:
        raise _invalid()
    if (
        payload.get("repository") != "StrayForest/old_sparky"
        or payload.get("workflow_path")
        != ".github/workflows/platform-production-external-load.yml"
        or payload.get("head_branch") != "dev"
        or payload.get("event") != "workflow_dispatch"
        or payload.get("status") != "completed"
        or payload.get("conclusion") != "failure"
    ):
        raise _invalid()
    head_sha = _require_string(payload, "head_sha")
    if SHA_RE.fullmatch(head_sha) is None:
        raise _invalid()
    expected_jobs = {
        "validate-external-inputs": "failure",
        "fixture-setup": "skipped",
        "load-client": "skipped",
        "cpu-diagnostic-pair": "skipped",
    }
    jobs = payload.get("jobs")
    if not isinstance(jobs, Mapping) or set(jobs) != set(expected_jobs):
        raise _invalid()
    normalized_jobs: dict[str, dict[str, str]] = {}
    for name, expected_conclusion in expected_jobs.items():
        row = jobs.get(name)
        if (
            not isinstance(row, Mapping)
            or set(row) != {"status", "conclusion"}
            or row.get("status") != "completed"
            or row.get("conclusion") != expected_conclusion
        ):
            raise _invalid()
        normalized_jobs[name] = {"status": "completed", "conclusion": expected_conclusion}

    expected_finalizer_steps = {
        "Configure finalizer SSH",
        "Signal fixture completion and collect origin evidence",
        "Exact cleanup of external fixture",
    }
    finalizer_steps = payload.get("finalizer_steps")
    if (
        not isinstance(finalizer_steps, Mapping)
        or set(finalizer_steps) != expected_finalizer_steps
        or any(value != "skipped" for value in finalizer_steps.values())
    ):
        raise _invalid()

    return {
        "schema": 1,
        "load_run_id": load_run_id,
        "load_run_attempt": load_run_attempt,
        "repository": "StrayForest/old_sparky",
        "workflow_path": ".github/workflows/platform-production-external-load.yml",
        "head_branch": "dev",
        "head_sha": head_sha,
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "failure",
        "jobs": normalized_jobs,
        "finalizer_steps": {
            name: "skipped" for name in sorted(expected_finalizer_steps)
        },
    }


def validate_deployment_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the complete production deployment handoff object."""

    payload = _require_mapping(payload)
    legacy_keys = {
        "schema",
        "mode",
        "runtime_profile",
        "release_slug",
        "target_sha",
        "artifact_remote_dir",
        "classifier_run_id",
        "classifier_run_attempt",
        "web_compression",
    }
    host_tools_key = "host_tools"
    baseline_key = "baseline_identity"
    candidate_gate_key = "candidate_gate"
    baseline_gate_key = "baseline_candidate_gate"
    security_digest_key = "security_provenance_digest"
    baseline_proof_key = "baseline_runtime_proof_digest"
    compatibility_receipt_key = "baseline_compatibility_receipt"
    compatibility_digest_key = "baseline_compatibility_receipt_sha256"
    candidate_keys = legacy_keys | {
        host_tools_key, baseline_key, candidate_gate_key, baseline_gate_key,
        security_digest_key, baseline_proof_key, compatibility_receipt_key,
        compatibility_digest_key,
    }
    if set(payload) == legacy_keys:
        schema_with_host_tools = False
    elif set(payload) == legacy_keys | {host_tools_key}:
        schema_with_host_tools = True
        schema_with_baseline = False
    elif set(payload) == legacy_keys | {host_tools_key, baseline_key}:
        schema_with_host_tools = True
        schema_with_baseline = True
    elif set(payload) == candidate_keys:
        schema_with_host_tools = True
        schema_with_baseline = True
        schema_with_candidate_gates = True
    else:
        raise _invalid()
    if set(payload) == legacy_keys:
        schema_with_baseline = False
        schema_with_candidate_gates = False
    elif set(payload) != candidate_keys:
        schema_with_candidate_gates = False
    if schema_with_host_tools:
        if schema_with_candidate_gates:
            if payload.get("schema") not in (6, "6", 7, "7"):
                raise _invalid()
        else:
            expected_schema = (3, "3") if schema_with_baseline else (2, "2")
            if payload.get("schema") not in expected_schema:
                raise _invalid()
    else:
        _validate_schema(payload.get("schema"))
    mode = _require_string(payload, "mode")
    if mode not in DEPLOY_MODES:
        raise _invalid()
    if mode == "deploy" and not schema_with_candidate_gates:
        raise _invalid()
    runtime_profile = _require_string(payload, "runtime_profile")
    if runtime_profile not in DEPLOY_RUNTIME_PROFILES:
        raise _invalid()
    target_sha = _require_string(payload, "target_sha")
    if SHA_RE.fullmatch(target_sha) is None:
        raise _invalid()
    release_slug = _require_string(payload, "release_slug")
    if (
        not release_slug.isascii()
        or DEPLOY_RELEASE_SLUG_RE.fullmatch(release_slug) is None
        or not release_slug.endswith(f"-{target_sha[:12]}")
    ):
        raise _invalid()
    artifact_remote_dir = _require_string(payload, "artifact_remote_dir")
    if (
        not artifact_remote_dir.isascii()
        or ARTIFACT_REMOTE_DIR_RE.fullmatch(artifact_remote_dir) is None
    ):
        raise _invalid()
    classifier_run_id = _validate_run_id(payload.get("classifier_run_id"))
    classifier_run_attempt = _validate_run_id(payload.get("classifier_run_attempt"))
    web_compression = _require_string(payload, "web_compression")
    if web_compression not in {"enabled", "disabled"}:
        raise _invalid()
    result: dict[str, Any] = {
        "schema": "1",
        "mode": mode,
        "runtime_profile": runtime_profile,
        "release_slug": release_slug,
        "target_sha": target_sha,
        "artifact_remote_dir": artifact_remote_dir,
        "classifier_run_id": classifier_run_id,
        "classifier_run_attempt": classifier_run_attempt,
        "web_compression": web_compression,
    }
    if schema_with_host_tools:
        result["schema"] = str(payload["schema"]) if schema_with_candidate_gates else ("3" if schema_with_baseline else "2")
        result[host_tools_key] = validate_host_tools_payload(payload.get(host_tools_key))
    if schema_with_baseline:
        if mode != "deploy":
            raise _invalid()
        result[baseline_key] = validate_release_baseline_payload(payload.get(baseline_key))
    if schema_with_candidate_gates:
        if mode != "deploy":
            raise _invalid()
        security_digest = _require_string(payload, security_digest_key)
        baseline_proof_digest = _require_string(payload, baseline_proof_key)
        for digest in (security_digest, baseline_proof_digest):
            if digest != "none" and not (
                HEX_DIGEST_RE.fullmatch(digest) is not None
                or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is not None
            ):
                raise _invalid()
        workflow_run_id = _validate_run_id(_require_mapping(payload[candidate_gate_key]).get("workflow_run_id"))
        workflow_run_attempt = _validate_run_id(_require_mapping(payload[candidate_gate_key]).get("workflow_run_attempt"))
        result[candidate_gate_key] = validate_candidate_gate_envelope(
            payload[candidate_gate_key],
            expected_source_sha=target_sha,
            expected_release_slug=release_slug,
            classifier_run_id=classifier_run_id,
            classifier_run_attempt=classifier_run_attempt,
            workflow_run_id=workflow_run_id,
            workflow_run_attempt=workflow_run_attempt,
            security_provenance_digest=security_digest,
            baseline_runtime_proof_digest=baseline_proof_digest,
        )
        baseline = result[baseline_key]
        result[baseline_gate_key] = validate_candidate_gate_envelope(
            payload[baseline_gate_key],
            expected_source_sha=baseline["source_sha"],
            expected_release_slug=baseline["release_slug"],
            classifier_run_id=classifier_run_id,
            classifier_run_attempt=classifier_run_attempt,
            workflow_run_id=workflow_run_id,
            workflow_run_attempt=workflow_run_attempt,
            security_provenance_digest=security_digest,
            baseline_runtime_proof_digest=baseline_proof_digest,
        )
        if (
            payload[baseline_gate_key]["archive_origin"]["release_json_sha256"]
            != baseline["release_json_sha256"]
        ):
            raise _invalid()
        compatibility, compatibility_digest = validate_baseline_compatibility_receipt(
            payload.get(compatibility_receipt_key),
            payload.get(compatibility_digest_key),
            baseline_archive=result[baseline_gate_key]["archive_origin"],
            candidate_archive=result[candidate_gate_key]["archive_origin"],
        )
        result[compatibility_receipt_key] = compatibility
        result[compatibility_digest_key] = compatibility_digest
        result[security_digest_key] = security_digest
        result[baseline_proof_key] = baseline_proof_digest
    return result


def validate_runtime_profile_switch_payload(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate one closed, profile-only production handoff."""

    payload = _require_mapping(payload)
    required = {
        "schema",
        "confirmation",
        "target_sha",
        "expected_profile",
        "target_profile",
        "host_tools_sha",
        "security_run_id",
        "security_run_attempt",
        "run_id",
        "run_attempt",
    }
    if set(payload) != required:
        raise _invalid()
    _validate_schema(payload.get("schema"))
    confirmation = _require_string(payload, "confirmation")
    if confirmation != RUNTIME_PROFILE_SWITCH_CONFIRMATION:
        raise _invalid()
    target_sha = _require_string(payload, "target_sha")
    host_tools_sha = _require_string(payload, "host_tools_sha")
    if SHA_RE.fullmatch(target_sha) is None or SHA_RE.fullmatch(host_tools_sha) is None:
        raise _invalid()
    expected_profile = _require_string(payload, "expected_profile")
    target_profile = _require_string(payload, "target_profile")
    if (
        expected_profile not in RUNTIME_PROFILE_SWITCH_PROFILES
        or target_profile not in RUNTIME_PROFILE_SWITCH_PROFILES
        or expected_profile == target_profile
    ):
        raise _invalid()
    return {
        "schema": 1,
        "confirmation": confirmation,
        "target_sha": target_sha,
        "expected_profile": expected_profile,
        "target_profile": target_profile,
        "host_tools_sha": host_tools_sha,
        "security_run_id": _validate_run_id(payload.get("security_run_id")),
        "security_run_attempt": _validate_run_id(payload.get("security_run_attempt")),
        "run_id": _validate_run_id(payload.get("run_id")),
        "run_attempt": _validate_run_id(payload.get("run_attempt")),
    }


def validate_release_baseline_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the exact tuple that the immutable supervisor rechecks."""

    payload = _require_mapping(payload)
    keys = {
        "schema",
        "source_sha",
        "release_slug",
        "release_json_sha256",
        "current_link_dev",
        "current_link_ino",
        "release_dev",
        "release_ino",
        "pending_operation",
    }
    _require_exact_keys(payload, keys)
    if (
        type(payload.get("schema")) is not int
        or payload.get("schema") != 1
        or payload.get("pending_operation") is not False
    ):
        raise _invalid()
    source_sha = _require_string(payload, "source_sha")
    release_slug = _require_string(payload, "release_slug")
    receipt_digest = _require_string(payload, "release_json_sha256")
    if (
        SHA_RE.fullmatch(source_sha) is None
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}", release_slug) is None
        or HEX_DIGEST_RE.fullmatch(receipt_digest) is None
    ):
        raise _invalid()
    identity: dict[str, Any] = {
        "schema": 1,
        "source_sha": source_sha,
        "release_slug": release_slug,
        "release_json_sha256": receipt_digest,
        "pending_operation": False,
    }
    for name in ("current_link_dev", "current_link_ino", "release_dev", "release_ino"):
        value = payload.get(name)
        if type(value) is not int or value < 0 or value > 2**63 - 1:
            raise _invalid()
        identity[name] = value
    return identity


def validate_candidate_gate_envelope(
    payload: Mapping[str, Any],
    *,
    expected_source_sha: str,
    expected_release_slug: str,
    classifier_run_id: str,
    classifier_run_attempt: str,
    workflow_run_id: str,
    workflow_run_attempt: str,
    security_provenance_digest: str,
    baseline_runtime_proof_digest: str,
) -> dict[str, Any]:
    """Validate one exact receipt transport envelope and its archive origin."""

    payload = _require_mapping(payload)
    _require_exact_keys(payload, CANDIDATE_GATE_KEYS)
    if type(payload.get("schema_version")) is not int or payload.get("schema_version") != 1:
        raise _invalid()
    receipt = _require_mapping(payload.get("receipt"))
    _require_exact_keys(receipt, CANDIDATE_RECEIPT_KEYS)
    receipt_sha256 = _require_string(payload, "receipt_sha256")
    receipt_artifact_id = _validate_run_id(payload.get("receipt_artifact_id"))
    receipt_artifact_digest = _require_string(payload, "receipt_artifact_digest")
    gate_workflow_run_id = _validate_run_id(payload.get("workflow_run_id"))
    gate_workflow_run_attempt = _validate_run_id(payload.get("workflow_run_attempt"))
    if (
        HEX_DIGEST_RE.fullmatch(receipt_sha256) is None
        or re.fullmatch(r"sha256:[0-9a-f]{64}", receipt_artifact_digest) is None
        or gate_workflow_run_id != workflow_run_id
        or gate_workflow_run_attempt != workflow_run_attempt
    ):
        raise _invalid()

    archive = _require_mapping(payload.get("archive_origin"))
    _require_exact_keys(archive, ARCHIVE_ORIGIN_KEYS)
    archive_source_sha = _require_string(archive, "source_sha")
    archive_slug = _require_string(archive, "release_slug")
    archive_release_json_sha256 = _require_string(archive, "release_json_sha256")
    archive_sha256 = _require_string(archive, "artifact_sha256")
    outer_artifact_id = _validate_run_id(archive.get("outer_artifact_id"))
    outer_artifact_digest = _require_string(archive, "outer_artifact_digest")
    archive_run_id = _validate_run_id(archive.get("run_id"))
    archive_run_attempt = _validate_run_id(archive.get("run_attempt"))
    slug_match = re.fullmatch(
        r"gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})",
        archive_slug,
    )
    if (
        SHA_RE.fullmatch(archive_source_sha) is None
        or HEX_DIGEST_RE.fullmatch(archive_release_json_sha256) is None
        or HEX_DIGEST_RE.fullmatch(archive_sha256) is None
        or re.fullmatch(r"sha256:[0-9a-f]{64}", outer_artifact_digest) is None
        or slug_match is None
        or slug_match.group(1) != archive_run_id
        or slug_match.group(2) != archive_run_attempt
        or slug_match.group(3) != archive_source_sha[:12]
        or archive_source_sha != expected_source_sha
        or archive_slug != expected_release_slug
    ):
        raise _invalid()

    try:
        receipt_bytes = (
            json.dumps(receipt, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
            + "\n"
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError):
        raise _invalid() from None
    if hashlib.sha256(receipt_bytes).hexdigest() != receipt_sha256:
        raise _invalid()
    receipt_bindings = {
        "source_sha": archive_source_sha,
        "release_slug": archive_slug,
        "artifact_sha256": archive_sha256,
        "outer_artifact_id": outer_artifact_id,
        "outer_artifact_digest": outer_artifact_digest,
        "workflow_run_id": gate_workflow_run_id,
        "workflow_run_attempt": gate_workflow_run_attempt,
        "classifier_run_id": classifier_run_id,
        "classifier_run_attempt": classifier_run_attempt,
        "security_provenance_digest": None if security_provenance_digest == "none" else security_provenance_digest,
        "baseline_runtime_proof_digest": None if baseline_runtime_proof_digest == "none" else baseline_runtime_proof_digest,
    }
    if (
        type(receipt.get("schema_version")) is not int
        or receipt.get("schema_version") != 1
        or receipt.get("kind") != "platform-candidate-acceptance"
        or receipt.get("status") != "passed"
        or any(receipt.get(key) != expected for key, expected in receipt_bindings.items())
    ):
        raise _invalid()
    return {
        "schema_version": 1,
        "receipt": dict(receipt),
        "receipt_sha256": receipt_sha256,
        "receipt_artifact_id": receipt_artifact_id,
        "receipt_artifact_digest": receipt_artifact_digest,
        "workflow_run_id": gate_workflow_run_id,
        "workflow_run_attempt": gate_workflow_run_attempt,
        "archive_origin": {
            "source_sha": archive_source_sha,
            "release_slug": archive_slug,
            "release_json_sha256": archive_release_json_sha256,
            "artifact_sha256": archive_sha256,
            "outer_artifact_id": outer_artifact_id,
            "outer_artifact_digest": outer_artifact_digest,
            "run_id": archive_run_id,
            "run_attempt": archive_run_attempt,
        },
    }


def validate_baseline_compatibility_receipt(
    value: Mapping[str, Any],
    receipt_sha256: object,
    *,
    baseline_archive: Mapping[str, Any],
    candidate_archive: Mapping[str, Any],
) -> tuple[dict[str, Any], str]:
    """Validate the immutable E-to-P schema compatibility proof."""
    value = _require_mapping(value)
    _require_exact_keys(value, BASELINE_COMPATIBILITY_KEYS)
    if type(value.get("schema_version")) is not int or value.get("schema_version") != 1:
        raise _invalid()
    if value.get("kind") != "platform-candidate-baseline-compatibility" or value.get("status") != "passed":
        raise _invalid()

    def identity(raw: object, expected: Mapping[str, Any]) -> dict[str, str]:
        item = _require_mapping(raw)
        _require_exact_keys(item, BASELINE_COMPATIBILITY_IDENTITY_KEYS)
        result: dict[str, str] = {}
        for field in ("source_sha", "release_slug", "artifact_sha256", "release_json_sha256", "outer_artifact_id", "outer_artifact_digest", "run_id", "run_attempt"):
            result[field] = _require_string(item, field)
        slug = result["release_slug"]
        match = re.fullmatch(r"gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})", slug)
        if (
            SHA_RE.fullmatch(result["source_sha"]) is None
            or HEX_DIGEST_RE.fullmatch(result["artifact_sha256"]) is None
            or HEX_DIGEST_RE.fullmatch(result["release_json_sha256"]) is None
            or re.fullmatch(r"sha256:[0-9a-f]{64}", result["outer_artifact_digest"]) is None
            or match is None or match.group(1) != result["run_id"]
            or match.group(2) != result["run_attempt"]
            or match.group(3) != result["source_sha"][:12]
            or result != {key: str(expected.get(key)) for key in BASELINE_COMPATIBILITY_IDENTITY_KEYS}
        ):
            raise _invalid()
        if _validate_run_id(item.get("outer_artifact_id")) != result["outer_artifact_id"]:
            raise _invalid()
        for field in ("run_id", "run_attempt"):
            if _validate_run_id(item.get(field)) != result[field]:
                raise _invalid()
        return result

    baseline = identity(value.get("baseline"), baseline_archive)
    candidate = identity(value.get("candidate"), candidate_archive)
    alembic = _require_mapping(value.get("alembic"))
    _require_exact_keys(alembic, BASELINE_COMPATIBILITY_ALEMBIC_KEYS)
    baseline_head = _require_string(alembic, "baseline_head")
    candidate_head = _require_string(alembic, "candidate_head")
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", baseline_head)
        or baseline_head != candidate_head
        or HEX_DIGEST_RE.fullmatch(_require_string(alembic, "baseline_revisions_sha256")) is None
        or alembic.get("baseline_revisions_sha256") != alembic.get("candidate_revisions_sha256")
        or HEX_DIGEST_RE.fullmatch(_require_string(alembic, "candidate_revisions_sha256")) is None
        or type(alembic.get("revision_count")) is not int
        or alembic["revision_count"] < 0
    ):
        raise _invalid()
    checks = _require_mapping(value.get("checks"))
    _require_exact_keys(checks, set(BASELINE_COMPATIBILITY_CHECKS))
    if checks != BASELINE_COMPATIBILITY_CHECKS:
        raise _invalid()
    digest = _require_string({"digest": receipt_sha256}, "digest")
    if HEX_DIGEST_RE.fullmatch(digest) is None:
        raise _invalid()
    canonical = (
        json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("ascii")
    if hashlib.sha256(canonical).hexdigest() != digest:
        raise _invalid()
    return dict(value), digest


def validate_host_tools_payload(payload: Mapping[str, Any]) -> dict[str, str]:
    """Validate the closed host-tools handoff consumed before production SSH.

    The handoff binds the API artifact envelope, the attested inner bundle and
    the exact contract sidecars used to validate the immutable host generation.
    Every value is serialized as a bounded string so runner and remote
    consumers share one representation.
    """

    payload = _require_mapping(payload)
    keys = {
        "schema",
        "target_sha",
        "host_tools_sha",
        "artifact_id",
        "artifact_name",
        "artifact_size",
        "artifact_digest",
        "bundle_sha256",
        "manifest_sha256",
        "capabilities_sha256",
        "files_contract_sha256",
        "modes_contract_sha256",
        "signer_workflow",
        "source_ref",
        "source_digest",
        "attestation_run_id",
        "attestation_run_attempt",
        "attestation_job_id",
    }
    _require_exact_keys(payload, keys)
    _validate_schema(payload.get("schema"))
    target_sha = _require_string(payload, "target_sha")
    host_tools_sha = _require_string(payload, "host_tools_sha")
    if SHA_RE.fullmatch(target_sha) is None or SHA_RE.fullmatch(host_tools_sha) is None:
        raise _invalid()
    artifact_id = _validate_run_id(payload.get("artifact_id"))
    artifact_name = _require_string(payload, "artifact_name")
    if HOST_TOOLS_ARTIFACT_NAME_RE.fullmatch(artifact_name) is None:
        raise _invalid()
    artifact_size = _validate_positive_integer(payload.get("artifact_size"), maximum=8 * 1024 * 1024)
    for field in (
        "artifact_digest",
        "bundle_sha256",
        "manifest_sha256",
        "capabilities_sha256",
        "files_contract_sha256",
        "modes_contract_sha256",
    ):
        value = _require_string(payload, field)
        if HEX_DIGEST_RE.fullmatch(value) is None:
            raise _invalid()
    signer_workflow = _require_string(payload, "signer_workflow")
    source_ref = _require_string(payload, "source_ref")
    source_digest = _require_string(payload, "source_digest")
    if signer_workflow != HOST_TOOLS_SIGNER_WORKFLOW or source_ref != "refs/heads/dev":
        raise _invalid()
    if source_digest != target_sha:
        raise _invalid()
    attestation_run_id = _validate_run_id(payload.get("attestation_run_id"))
    attestation_run_attempt = _validate_run_id(payload.get("attestation_run_attempt"))
    attestation_job_id = _validate_run_id(payload.get("attestation_job_id"))
    artifact_match = re.fullmatch(
        r"platform-host-tools-bundle-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})",
        artifact_name,
    )
    if (
        artifact_match is None
        or artifact_match.group(1) != attestation_run_id
        or artifact_match.group(2) != attestation_run_attempt
    ):
        raise _invalid()
    return {
        "schema": "1",
        "target_sha": target_sha,
        "host_tools_sha": host_tools_sha,
        "artifact_id": artifact_id,
        "artifact_name": artifact_name,
        "artifact_size": artifact_size,
        "artifact_digest": _require_string(payload, "artifact_digest"),
        "bundle_sha256": _require_string(payload, "bundle_sha256"),
        "manifest_sha256": _require_string(payload, "manifest_sha256"),
        "capabilities_sha256": _require_string(payload, "capabilities_sha256"),
        "files_contract_sha256": _require_string(payload, "files_contract_sha256"),
        "modes_contract_sha256": _require_string(payload, "modes_contract_sha256"),
        "signer_workflow": signer_workflow,
        "source_ref": source_ref,
        "source_digest": source_digest,
        "attestation_run_id": attestation_run_id,
        "attestation_run_attempt": attestation_run_attempt,
        "attestation_job_id": attestation_job_id,
    }


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, value in pairs:
        if key in payload:
            raise _invalid()
        payload[key] = value
    return payload


def _load_json_bytes(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_INPUT_BYTES:
        raise _invalid()
    try:
        decoded = raw.decode("utf-8")
        payload = json.loads(decoded, object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise _invalid() from exc
    if not isinstance(payload, dict):
        raise _invalid()
    return payload


def load_control_email_stdin() -> str:
    """Read one closed control-identity envelope from stdin.

    The value is returned only to a caller that captures this function's
    bounded output through a private local pipe.  It is never included in an
    error or otherwise logged.
    """

    try:
        raw = sys.stdin.buffer.read(MAX_CONTROL_EMAIL_STDIN_BYTES + 1)
    except (AttributeError, OSError) as exc:
        raise _invalid() from exc
    if len(raw) > MAX_CONTROL_EMAIL_STDIN_BYTES:
        raise _invalid()
    payload = _load_json_bytes(raw)
    if set(payload) != {"schema", "control_email"} or type(payload.get("schema")) is not int or payload["schema"] != 1:
        raise _invalid()
    return validate_control_email(payload.get("control_email"))


def _reject_symlink_components(path: Path) -> None:
    """Reject a path whose leaf or any existing ancestor is a symlink."""

    if not path.is_absolute():
        raise _invalid()
    for component in (path, *path.parents):
        try:
            metadata = component.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _invalid() from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise _invalid()


def load_payload(path: Path, *, mode: str) -> dict[str, Any]:
    try:
        _reject_symlink_components(path)
    except WorkflowInputError:
        raise
    if path.is_symlink() or not path.is_file():
        raise _invalid()
    try:
        raw = path.read_bytes()
    except (OSError, ValueError) as exc:
        raise _invalid() from exc
    payload = _load_json_bytes(raw)
    if mode == "external":
        return validate_external_payload(payload)
    if mode == "live":
        return validate_live_payload(payload)
    if mode == "cleanup":
        return validate_cleanup_payload(payload)
    if mode == "deployment":
        return validate_deployment_payload(payload)
    if mode == "runtime-profile-switch":
        return validate_runtime_profile_switch_payload(payload)
    if mode == "host-tools":
        return validate_host_tools_payload(payload)
    raise _invalid()


def load_stdin_payload(*, mode: str) -> dict[str, Any]:
    if mode == "cpu-diagnostic":
        try:
            raw = sys.stdin.buffer.read(MAX_CPU_DIAGNOSTIC_INPUT_BYTES + 1)
        except (AttributeError, OSError) as exc:
            raise _invalid() from exc
        if len(raw) > MAX_CPU_DIAGNOSTIC_INPUT_BYTES:
            raise _invalid()
        payload = _load_json_bytes(raw)
        try:
            canonical = json.dumps(
                payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
            ).encode("ascii") + b"\n"
        except (TypeError, ValueError, UnicodeError) as exc:
            raise _invalid() from exc
        if raw != canonical:
            raise _invalid()
        return validate_cpu_diagnostic_payload(payload)
    if mode == "cpu-memory-watch":
        try:
            raw = sys.stdin.buffer.read(MAX_CPU_DIAGNOSTIC_INPUT_BYTES + 1)
        except (AttributeError, OSError) as exc:
            raise _invalid() from exc
        if len(raw) > MAX_CPU_DIAGNOSTIC_INPUT_BYTES:
            raise _invalid()
        payload = _load_json_bytes(raw)
        try:
            canonical = json.dumps(
                payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
            ).encode("ascii") + b"\n"
        except (TypeError, ValueError, UnicodeError) as exc:
            raise _invalid() from exc
        if raw != canonical:
            raise _invalid()
        return validate_ssr_capacity_memory_watch_payload(payload)
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        raise _invalid() from exc
    payload = _load_json_bytes(raw)
    if mode == "external":
        return validate_external_payload(payload)
    if mode == "live":
        return validate_live_payload(payload)
    if mode == "cleanup":
        return validate_cleanup_payload(payload)
    if mode == "deployment":
        return validate_deployment_payload(payload)
    if mode == "runtime-profile-switch":
        return validate_runtime_profile_switch_payload(payload)
    if mode == "host-tools":
        return validate_host_tools_payload(payload)
    raise _invalid()


def _write_private_json(path: Path, payload: Mapping[str, str]) -> None:
    """Atomically publish a mode-600 JSON handoff without following a symlink."""

    if not path.is_absolute():
        raise _invalid()
    _reject_symlink_components(path)
    parent = path.parent
    temporary: Path | None = None
    try:
        parent_stat = parent.lstat()
    except OSError as exc:
        raise _invalid() from exc
    if stat.S_ISLNK(parent_stat.st_mode) or not stat.S_ISDIR(parent_stat.st_mode):
        raise _invalid()
    try:
        destination_stat = path.lstat()
    except FileNotFoundError:
        destination_stat = None
    except OSError as exc:
        raise _invalid() from exc
    if destination_stat is not None and stat.S_ISLNK(destination_stat.st_mode):
        raise _invalid()
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=".workflow-input-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            os.chmod(handle.fileno(), 0o600)
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except OSError as exc:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise _invalid() from exc


def _external_from_args(args: argparse.Namespace) -> dict[str, str]:
    payload: dict[str, Any] = {
        "schema": 1,
        "confirmation": args.confirmation,
        "target_sha": args.target_sha,
        "control_email": args.control_email,
        "setup_concurrency": args.setup_concurrency,
        "run_id": args.run_id,
        "profile": args.profile,
        "tournament_count": args.tournament_count,
        "users_per_tournament": args.users_per_tournament,
        "timeout_diagnostics": args.timeout_diagnostics,
    }
    return validate_external_payload(payload)


def _live_from_args(args: argparse.Namespace) -> dict[str, str]:
    return validate_live_payload(
        {
            "schema": 1,
            "base_url": args.base_url,
            "provision": args.provision,
            "marker": args.marker,
            "target_sha": args.target_sha,
        }
    )


def _cleanup_from_args(args: argparse.Namespace) -> dict[str, str]:
    payload: dict[str, Any] = {
        "schema": 1,
        "target_sha": args.target_sha,
        "control_email": args.control_email,
        "load_run_id": args.load_run_id,
        "cleanup_run_id": args.cleanup_run_id,
    }
    return validate_cleanup_payload(payload)


def _deployment_from_args(args: argparse.Namespace) -> dict[str, str]:
    payload: dict[str, Any] = {
        "schema": 1,
        "mode": args.mode,
        "runtime_profile": args.runtime_profile,
        "release_slug": args.release_slug,
        "target_sha": args.target_sha,
        "artifact_remote_dir": args.artifact_remote_dir,
        "classifier_run_id": args.classifier_run_id,
        "classifier_run_attempt": args.classifier_run_attempt,
        "web_compression": args.web_compression,
    }
    return validate_deployment_payload(payload)


def _runtime_profile_switch_from_args(args: argparse.Namespace) -> dict[str, str]:
    return validate_runtime_profile_switch_payload(
        {
            "schema": 1,
            "confirmation": args.confirmation,
            "target_sha": args.target_sha,
            "expected_profile": args.expected_profile,
            "target_profile": args.target_profile,
            "host_tools_sha": args.host_tools_sha,
            "security_run_id": args.security_run_id,
            "security_run_attempt": args.security_run_attempt,
            "run_id": args.run_id,
            "run_attempt": args.run_attempt,
        }
    )


def _host_tools_from_args(args: argparse.Namespace) -> dict[str, str]:
    payload: dict[str, Any] = {
        "schema": 1,
        "target_sha": args.target_sha,
        "host_tools_sha": args.host_tools_sha,
        "artifact_id": args.artifact_id,
        "artifact_name": args.artifact_name,
        "artifact_size": args.artifact_size,
        "artifact_digest": args.artifact_digest,
        "bundle_sha256": args.bundle_sha256,
        "manifest_sha256": args.manifest_sha256,
        "capabilities_sha256": args.capabilities_sha256,
        "files_contract_sha256": args.files_contract_sha256,
        "modes_contract_sha256": args.modes_contract_sha256,
        "signer_workflow": args.signer_workflow,
        "source_ref": args.source_ref,
        "source_digest": args.source_digest,
        "attestation_run_id": args.attestation_run_id,
        "attestation_run_attempt": args.attestation_run_attempt,
        "attestation_job_id": args.attestation_job_id,
    }
    return validate_host_tools_payload(payload)


def _parser() -> argparse.ArgumentParser:
    parser = _WorkflowInputArgumentParser(
        description="Validate production workflow handoff data"
    )
    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
        parser_class=_WorkflowInputArgumentParser,
    )

    email = subparsers.add_parser("email")
    email.add_argument("--value", required=True)

    subparsers.add_parser("control-email-json-stdin")

    marker = subparsers.add_parser("marker")
    marker.add_argument("--value", required=True)

    confirmation = subparsers.add_parser("confirmation")
    confirmation.add_argument("--value", required=True)
    confirmation.add_argument("--expected", required=True)

    sha = subparsers.add_parser("sha")
    sha.add_argument("--value", required=True)

    run_id = subparsers.add_parser("run-id")
    run_id.add_argument("--value", required=True)

    bounded_integer = subparsers.add_parser("bounded-int")
    bounded_integer.add_argument("--value", required=True)
    bounded_integer.add_argument("--minimum", required=True, type=int)
    bounded_integer.add_argument("--maximum", required=True, type=int)

    timestamp = subparsers.add_parser("utc-timestamp")
    timestamp.add_argument("--value", required=True)

    external = subparsers.add_parser("external")
    external.add_argument("--output", type=Path, required=True)
    external.add_argument("--confirmation", required=True)
    external.add_argument("--target-sha", required=True)
    external.add_argument("--control-email", required=True)
    external.add_argument("--setup-concurrency", required=True)
    external.add_argument("--run-id", required=True)
    external.add_argument("--profile", required=True)
    external.add_argument("--tournament-count", required=True)
    external.add_argument("--users-per-tournament", required=True)
    external.add_argument("--timeout-diagnostics", required=True)

    live = subparsers.add_parser("live")
    live.add_argument("--output", type=Path, required=True)
    live.add_argument("--base-url", required=True)
    live.add_argument("--provision", required=True)
    live.add_argument("--marker", required=True)
    live.add_argument("--target-sha", required=True)

    cleanup = subparsers.add_parser("cleanup")
    cleanup.add_argument("--output", type=Path, required=True)
    cleanup.add_argument("--target-sha", required=True)
    cleanup.add_argument("--control-email", required=True)
    cleanup.add_argument("--load-run-id", required=True)
    cleanup.add_argument("--cleanup-run-id", required=True)

    deployment = subparsers.add_parser("deployment")
    deployment.add_argument("--output", type=Path, required=True)
    deployment.add_argument("--mode", required=True)
    deployment.add_argument("--runtime-profile", required=True)
    deployment.add_argument("--release-slug", required=True)
    deployment.add_argument("--target-sha", required=True)
    deployment.add_argument("--artifact-remote-dir", required=True)
    deployment.add_argument("--classifier-run-id", required=True)
    deployment.add_argument("--classifier-run-attempt", required=True)
    deployment.add_argument("--web-compression", required=True)

    runtime_profile_switch = subparsers.add_parser("runtime-profile-switch")
    runtime_profile_switch.add_argument("--output", type=Path, required=True)
    runtime_profile_switch.add_argument("--confirmation", required=True)
    runtime_profile_switch.add_argument("--target-sha", required=True)
    runtime_profile_switch.add_argument("--expected-profile", required=True)
    runtime_profile_switch.add_argument("--target-profile", required=True)
    runtime_profile_switch.add_argument("--host-tools-sha", required=True)
    runtime_profile_switch.add_argument("--security-run-id", required=True)
    runtime_profile_switch.add_argument("--security-run-attempt", required=True)
    runtime_profile_switch.add_argument("--run-id", required=True)
    runtime_profile_switch.add_argument("--run-attempt", required=True)

    host_tools = subparsers.add_parser("host-tools")
    host_tools.add_argument("--input", type=Path)
    host_tools.add_argument("--output", type=Path)
    for argument in (
        "target-sha",
        "host-tools-sha",
        "artifact-id",
        "artifact-name",
        "artifact-size",
        "artifact-digest",
        "bundle-sha256",
        "manifest-sha256",
        "capabilities-sha256",
        "files-contract-sha256",
        "modes-contract-sha256",
        "signer-workflow",
        "source-ref",
        "source-digest",
        "attestation-run-id",
        "attestation-run-attempt",
        "attestation-job-id",
    ):
        host_tools.add_argument(f"--{argument}")

    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        if args.command == "email":
            validate_control_email(args.value)
            return 0
        if args.command == "control-email-json-stdin":
            print(load_control_email_stdin())
            return 0
        if args.command == "marker":
            validate_live_marker(args.value)
            return 0
        if args.command == "confirmation":
            validate_confirmation(args.value, args.expected)
            return 0
        if args.command == "sha":
            validate_target_sha(args.value)
            return 0
        if args.command == "run-id":
            validate_run_id(args.value)
            return 0
        if args.command == "bounded-int":
            validate_bounded_integer(
                args.value,
                minimum=args.minimum,
                maximum=args.maximum,
            )
            return 0
        if args.command == "utc-timestamp":
            validate_utc_timestamp(args.value)
            return 0
        if args.command == "external":
            _write_private_json(args.output, _external_from_args(args))
            return 0
        if args.command == "live":
            _write_private_json(args.output, _live_from_args(args))
            return 0
        if args.command == "cleanup":
            _write_private_json(args.output, _cleanup_from_args(args))
            return 0
        if args.command == "deployment":
            _write_private_json(args.output, _deployment_from_args(args))
            return 0
        if args.command == "runtime-profile-switch":
            _write_private_json(args.output, _runtime_profile_switch_from_args(args))
            return 0
        if args.command == "host-tools":
            if args.input is not None:
                payload = load_payload(args.input, mode="host-tools")
                print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
                return 0
            if args.output is None or any(
                getattr(args, argument.replace("-", "_")) is None
                for argument in (
                    "target-sha",
                    "host-tools-sha",
                    "artifact-id",
                    "artifact-name",
                    "artifact-size",
                    "artifact-digest",
                    "bundle-sha256",
                    "manifest-sha256",
                    "capabilities-sha256",
                    "files-contract-sha256",
                    "modes-contract-sha256",
                    "signer-workflow",
                    "source-ref",
                    "source-digest",
                    "attestation-run-id",
                    "attestation-run-attempt",
                    "attestation-job-id",
                )
            ):
                raise _invalid()
            _write_private_json(args.output, _host_tools_from_args(args))
            return 0
    except (WorkflowInputError, SystemExit):
        # argparse's own usage output is intentionally suppressed for dispatch
        # values: neither a rejected value nor a parser echo may reach logs.
        print("workflow input is invalid", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
