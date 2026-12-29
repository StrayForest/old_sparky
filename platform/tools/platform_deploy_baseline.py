#!/usr/bin/env python3
"""Validate the active production baseline against exact GitHub proof.

This module is intentionally pure over bounded snapshots collected by the
workflow. It has no token or network access; callers must provide a complete
paginated status collection and first-parent history from the exact target
checkout.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
import re
import time
from typing import Any
from urllib.parse import urlsplit

from tools.platform_ci_classifier import (
    CANDIDATE_PACKAGING_FILES,
    CANDIDATE_PACKAGING_REASON,
    HOST_TOOLS_PROVISIONING_FILES,
    DOCS_ONLY_GATE_IDS,
    DOCS_ONLY_REASON,
    DOCS_PREFIX,
    FULL_GATE_IDS,
    PROJECT_GUIDANCE_REASON,
    PROJECT_GUIDANCE_FILES,
    PROJECT_GUIDANCE_RUNTIME_REASON,
    PROJECT_GUIDANCE_RUNTIME_FILES,
    RECOVERY_BOOTSTRAP_FILES,
    RECOVERY_BOOTSTRAP_COMPANION_FILES,
    RECOVERY_BOOTSTRAP_REASON,
    STORAGE_OPERATIONS_FILES,
    STORAGE_OPERATIONS_TRIGGER_FILES,
    _is_candidate_packaging_only,
    ClassifierError,
    classify,
    classify_cumulative_baseline_paths,
    _is_recovery_bootstrap_only,
    _is_project_guidance_only,
    _is_project_guidance_runtime_only,
    route_files_without_root_guide,
    validate_manifest,
)
from tools.platform_workflow_provenance import (
    AUTODEPLOY_WORKFLOW_NAME,
    AUTODEPLOY_WORKFLOW_PATH,
    DEPLOY_STATUS_CONTEXT,
    DEPLOY_WORKFLOW_NAME,
    DEPLOY_WORKFLOW_PATH,
    GITHUB_SERVER_URL,
    SHA_RE,
    SECURITY_SUCCESS_DESCRIPTION,
    SECURITY_WORKFLOW_NAME,
    SECURITY_WORKFLOW_PATH,
    ProvenanceError,
    canonical_attempt_url,
    latest_context_status,
    parse_run_id,
    validate_actions_bot_status,
    validate_deployment_marker,
    validate_repository_identity,
    validate_workflow_run,
    _validate_job_rows,
)
from tools.platform_p12_predecessor_attestation import (
    classify_predecessor_identity as classify_p12_predecessor,
    validate_p12_deployment_marker,
    validate_predecessor_proof as validate_p12_predecessor_proof,
)


BASELINE_KEYS = frozenset(
    {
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
)


def _is_runtime_guidance_reconcile_union(files: Sequence[str]) -> bool:
    """Recognize the closed runtime-guidance plus verified tooling no-op family."""

    route_files = route_files_without_root_guide(files)
    tooling_triggers = RECOVERY_BOOTSTRAP_FILES | CANDIDATE_PACKAGING_FILES | HOST_TOOLS_PROVISIONING_FILES
    tooling_files = tooling_triggers | RECOVERY_BOOTSTRAP_COMPANION_FILES
    guidance_files = PROJECT_GUIDANCE_FILES | PROJECT_GUIDANCE_RUNTIME_FILES
    allowed_files = tooling_files | guidance_files
    return bool(
        any(path in PROJECT_GUIDANCE_RUNTIME_FILES for path in route_files)
        and any(path in tooling_triggers for path in route_files)
        and all(
            path in allowed_files or path.startswith(DOCS_PREFIX)
            for path in route_files
        )
    )
RELEASE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$")
HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
ATTEMPT_PATH_RE = re.compile(
    r"^/StrayForest/old_sparky/actions/runs/([1-9][0-9]{0,31})/attempts/([1-9][0-9]{0,31})$"
)
LEGACY_RUN_PATH_RE = re.compile(
    r"^/StrayForest/old_sparky/actions/runs/([1-9][0-9]{0,31})$"
)
LEGACY_RELEASE_SLUG_RE = re.compile(
    r"^gha-([1-9][0-9]{0,31})-1-([0-9]{8}T[0-9]{6}Z)$"
)
MAX_FIRST_PARENT_COMMITS = 8192
MAX_STATUS_ROWS = 10_000
MAX_JOB_ROWS = 10_000
MAX_IDENTITY_INTEGER = (1 << 63) - 1
BASELINE_RUNTIME_STATUS_CONTEXT = "platform-baseline-runtime"
BASELINE_RUNTIME_GATE_NAMES = frozenset(
    {
        "Authenticate internal baseline runtime proof",
        "Backend DB-free contours",
        "Backend PostgreSQL and Redis integration",
        "Backend privileged ephemeral contour (${{ matrix.shard }})",
        "Backend aggregate",
        "Python quality",
        "Security gates",
        "web-quality",
        "Web hermetic",
        "Web hermetic build",
        "Web hermetic core",
        "Web hermetic smoke (${{ matrix.shard }})",
        "Documentation consistency",
        "Migration scenarios",
        "Verification contract",
        "Conditional release runtime fixture",
        "Trusted dev immutable release runtime",
        "status-start",
        "status-final",
    }
)
BASELINE_RUNTIME_REUSED_SOURCE_GATE_NAMES = frozenset(
    {
        "Backend DB-free contours",
        "Backend PostgreSQL and Redis integration",
        "Backend privileged ephemeral contour (${{ matrix.shard }})",
        "Backend aggregate",
        "Python quality",
        "Security gates",
        "web-quality",
        "Web hermetic",
        "Web hermetic build",
        "Web hermetic core",
        "Web hermetic smoke (${{ matrix.shard }})",
        "Documentation consistency",
        "Migration scenarios",
        "Verification contract",
    }
)
BASELINE_RUNTIME_RECEIPT_KEYS = frozenset(
    {
        "schema",
        "proof_mode",
        "target_sha",
        "source_security_run_id",
        "source_security_run_attempt",
        "autodeploy_run_id",
        "autodeploy_run_attempt",
        "production_deploy_run_id",
        "production_deploy_run_attempt",
        "proof_run_id",
        "proof_run_attempt",
        "required_gates",
    }
)
BASELINE_RUNTIME_REQUIRED_GATES = frozenset(
    {
        "backend",
        "python-quality",
        "security",
        "migration",
        "docs",
        "web-quality",
        "web-hermetic",
        "verification-contract",
        "release-runtime",
        "release-runtime-real",
    }
)
BASELINE_RUNTIME_TITLE_RE = re.compile(
    r"^platform-baseline-runtime-v1:(?P<target>[0-9a-f]{40}):"
    r"s(?P<source_id>[1-9][0-9]{0,31})\.(?P<source_attempt>[1-9][0-9]{0,31}):"
    r"a(?P<auto_id>[1-9][0-9]{0,31})\.(?P<auto_attempt>[1-9][0-9]{0,31}):"
    r"d(?P<parent_id>[1-9][0-9]{0,31})\.(?P<parent_attempt>[1-9][0-9]{0,31}):"
    r"r(?P<proof_id>[1-9][0-9]{0,31})\.(?P<proof_attempt>[1-9][0-9]{0,31})\Z"
)
REPORT_ONLY_RECOVERY_CONFIRMATION = "RECOVERY_DEPLOY_REPORT_ONLY_INVALID_MARKER"


def validate_report_only_recovery_baseline(
    baseline: object,
    classifier_manifest: object,
    *,
    failed_run_id: int,
    failed_run_attempt: int,
    failed_source_sha: str,
    failed_release_json_sha256: str,
    target_sha: str,
    current_dev_sha: str,
    first_parent_shas: Sequence[str],
    confirmation: str,
) -> dict[str, object]:
    """Bind a typed recovery dispatch to the exact failed release and target.

    This exception authorizes only a new ordinary deployment after the
    operator attests that the exact previous failure was report-only.  The
    failed run/status and signed artifact are validated separately; their
    derived SHA, slug, and RELEASE.json digest must then equal the live host
    tuple captured by the pinned capability.  The deployment supervisor
    repeats that complete tuple comparison under both write locks.
    """

    baseline_row = _validate_baseline(baseline)
    if confirmation != REPORT_ONLY_RECOVERY_CONFIRMATION:
        raise ProvenanceError("recovery deployment confirmation is invalid")
    for value, field in (
        (failed_run_id, "failed run id"),
        (failed_run_attempt, "failed run attempt"),
    ):
        _positive_bounded_integer(value, field)
    if not isinstance(failed_source_sha, str) or SHA_RE.fullmatch(failed_source_sha) is None:
        raise ProvenanceError("failed release source SHA is invalid")
    if not isinstance(failed_release_json_sha256, str) or HEX_DIGEST_RE.fullmatch(
        failed_release_json_sha256
    ) is None:
        raise ProvenanceError("failed release identity digest is invalid")
    expected_slug = (
        f"gha-{failed_run_id}-{failed_run_attempt}-{failed_source_sha[:12]}"
    )
    if (
        baseline_row["source_sha"] != failed_source_sha
        or baseline_row["release_slug"] != expected_slug
        or baseline_row["release_json_sha256"] != failed_release_json_sha256
        or baseline_row["pending_operation"] is not False
    ):
        raise ProvenanceError("active release does not match the exact failed run artifact")

    if not isinstance(target_sha, str) or SHA_RE.fullmatch(target_sha) is None:
        raise ProvenanceError("recovery deployment target SHA is invalid")
    if not isinstance(current_dev_sha, str) or current_dev_sha != target_sha:
        raise ProvenanceError("recovery deployment target is not the current dev head")
    if failed_source_sha == target_sha:
        raise ProvenanceError("recovery deployment must target a new source SHA")
    if (
        not isinstance(first_parent_shas, Sequence)
        or isinstance(first_parent_shas, (str, bytes))
        or not first_parent_shas
        or first_parent_shas[0] != target_sha
        or failed_source_sha not in first_parent_shas
        or len(first_parent_shas) > MAX_FIRST_PARENT_COMMITS
        or any(not isinstance(sha, str) or SHA_RE.fullmatch(sha) is None for sha in first_parent_shas)
        or len(set(first_parent_shas)) != len(first_parent_shas)
    ):
        raise ProvenanceError("failed release is not an unambiguous first-parent ancestor")

    if not isinstance(classifier_manifest, Mapping):
        raise ProvenanceError("recovery classifier manifest is malformed")
    try:
        validate_manifest(classifier_manifest, expected_target_sha=target_sha)
    except ClassifierError as exc:
        raise ProvenanceError(f"recovery classifier manifest is invalid: {exc}") from exc
    manifest = classifier_manifest
    files = manifest.get("files")
    route_files = route_files_without_root_guide(files) if isinstance(files, list) else []
    if (
        manifest.get("target_sha") != target_sha
        or manifest.get("event") != "push"
        or manifest.get("class") != "full"
        or manifest.get("expected_gates") != list(FULL_GATE_IDS)
        or manifest.get("runtime_sensitive") is not True
        or manifest.get("deployable") is not False
        or manifest.get("fallback") is not False
        or manifest.get("reason") != RECOVERY_BOOTSTRAP_REASON
        or not isinstance(files, list)
        or not files
        or any(not isinstance(path, str) for path in files)
        or len(set(files)) != len(files)
        or not _is_recovery_bootstrap_only(route_files)
    ):
        raise ProvenanceError("classifier manifest is not the exact recovery-only route")
    return {
        "baseline": dict(baseline_row),
        "failed_run_id": failed_run_id,
        "failed_run_attempt": failed_run_attempt,
        "failed_source_sha": failed_source_sha,
        "target_sha": target_sha,
        "confirmation": confirmation,
    }


def _positive_bounded_integer(value: object, field: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value <= 0
        or value > MAX_IDENTITY_INTEGER
    ):
        raise ProvenanceError(f"baseline {field} is invalid")
    return value


def _nonnegative_bounded_integer(value: object, field: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > MAX_IDENTITY_INTEGER
    ):
        raise ProvenanceError(f"baseline {field} is invalid")
    return value


def _validate_baseline(baseline: object) -> Mapping[str, Any]:
    if not isinstance(baseline, Mapping) or set(baseline) != BASELINE_KEYS:
        raise ProvenanceError("active release baseline schema is invalid")
    if type(baseline.get("schema")) is not int or baseline["schema"] != 1:
        raise ProvenanceError("active release baseline schema is unsupported")
    source_sha = baseline.get("source_sha")
    if not isinstance(source_sha, str) or SHA_RE.fullmatch(source_sha) is None:
        raise ProvenanceError("active release source SHA is invalid")
    release_slug = baseline.get("release_slug")
    if (
        not isinstance(release_slug, str)
        or RELEASE_SLUG_RE.fullmatch(release_slug) is None
    ):
        raise ProvenanceError("active release slug is invalid")
    release_digest = baseline.get("release_json_sha256")
    if not isinstance(release_digest, str) or HEX_DIGEST_RE.fullmatch(release_digest) is None:
        raise ProvenanceError("active release receipt digest is invalid")
    _nonnegative_bounded_integer(baseline.get("current_link_dev"), "current link device")
    _positive_bounded_integer(baseline.get("current_link_ino"), "current link inode")
    _nonnegative_bounded_integer(baseline.get("release_dev"), "release device")
    _positive_bounded_integer(baseline.get("release_ino"), "release inode")
    if baseline.get("pending_operation") is not False:
        raise ProvenanceError("active release transaction is pending or unknown")
    return baseline


def classify_cumulative_baseline(
    incremental_manifest: object,
    cumulative_changed_paths: Sequence[str],
    *,
    expected_target_sha: str,
) -> dict[str, object]:
    """Reclassify the complete active-baseline-to-target path set.

    The incremental artifact is accepted only as one exact docs-only,
    recovery-bootstrap, or candidate-packaging manifest. The cumulative file
    list comes from the bounded first-parent diff and is reclassified here
    with the canonical router, so an incremental ``runtime_sensitive=false``
    result cannot hide older runtime-sensitive changes still present in the
    candidate range. A docs-only incremental source is accepted only when
    the complete active-release-to-target range is itself the canonical
    docs-only route.

    The result is a closed wrapper containing the canonical cumulative
    manifest and an explicit ``no_op`` flag. A pure recovery-bootstrap or
    candidate-packaging range is a verified no-op. A validated recovery
    input may also produce a no-op for a storage-triggered cumulative range
    limited to the closed recovery, storage-operations and docs families.
    That action decision does not rewrite canonical manifest fields. Callers
    must not build or activate an application release when ``no_op`` is true.
    """

    try:
        validate_manifest(incremental_manifest, expected_target_sha=expected_target_sha)
    except ClassifierError as exc:
        raise ProvenanceError(f"incremental classifier manifest is invalid: {exc}") from exc
    if not isinstance(incremental_manifest, Mapping):
        raise ProvenanceError("incremental classifier manifest is missing")
    incremental_files = incremental_manifest.get("files")
    incremental_route_files = (
        route_files_without_root_guide(incremental_files)
        if isinstance(incremental_files, list)
        else []
    )
    docs_only_source = bool(
        incremental_manifest.get("event") == "push"
        and incremental_manifest.get("class") == "docs-only"
        and incremental_manifest.get("expected_gates") == list(DOCS_ONLY_GATE_IDS)
        and incremental_manifest.get("fallback") is False
        and incremental_manifest.get("runtime_sensitive") is False
        and incremental_manifest.get("deployable") is False
        and incremental_manifest.get("reason") == DOCS_ONLY_REASON
        and isinstance(incremental_files, list)
        and bool(incremental_route_files)
        and all(isinstance(path, str) and path.startswith(DOCS_PREFIX) for path in incremental_route_files)
    )
    if (
        incremental_manifest.get("event") != "push"
        or incremental_manifest.get("fallback") is not False
        or not isinstance(incremental_files, list)
    ):
        raise ProvenanceError("incremental manifest is not an eligible non-fallback push route")
    if not docs_only_source and (
        incremental_manifest.get("class") != "full"
        or incremental_manifest.get("expected_gates") != list(FULL_GATE_IDS)
        or type(incremental_manifest.get("runtime_sensitive")) is not bool
        or incremental_manifest.get("deployable") is not False
    ):
        raise ProvenanceError("incremental manifest is not a full non-deployable source route")
    recovery_bootstrap_only = bool(
        _is_recovery_bootstrap_only(incremental_route_files)
        and incremental_manifest.get("reason") == RECOVERY_BOOTSTRAP_REASON
    )
    candidate_packaging_only = bool(
        _is_candidate_packaging_only(incremental_route_files)
        and incremental_manifest.get("reason") == CANDIDATE_PACKAGING_REASON
    )
    project_guidance_source = bool(
        incremental_manifest.get("class") == "full"
        and incremental_manifest.get("expected_gates") == list(FULL_GATE_IDS)
        and incremental_manifest.get("fallback") is False
        and incremental_manifest.get("runtime_sensitive") is False
        and incremental_manifest.get("deployable") is False
        and incremental_manifest.get("reason") == PROJECT_GUIDANCE_REASON
        and _is_project_guidance_only(incremental_files)
    )
    project_guidance_runtime_source = bool(
        incremental_manifest.get("class") == "full"
        and incremental_manifest.get("expected_gates") == list(FULL_GATE_IDS)
        and incremental_manifest.get("fallback") is False
        and incremental_manifest.get("runtime_sensitive") is True
        and incremental_manifest.get("deployable") is False
        and incremental_manifest.get("reason") == PROJECT_GUIDANCE_RUNTIME_REASON
        and _is_project_guidance_runtime_only(incremental_files)
    )
    reconcile_family_count = sum(
        (docs_only_source, recovery_bootstrap_only, candidate_packaging_only,
         project_guidance_source, project_guidance_runtime_source)
    )
    if reconcile_family_count != 1:
        raise ProvenanceError("incremental manifest is not one exact reconcile source family")
    if docs_only_source:
        # Reclassification is the canonical check for reason, exact gates,
        # path normalization and every remaining manifest field.
        try:
            canonical_incremental = classify(
                incremental_files,
                event="push",
                branch="dev",
                target_sha=expected_target_sha,
                repository_ready=True,
            )
        except ClassifierError as exc:
            raise ProvenanceError("incremental docs-only manifest cannot be reclassified") from exc
        if canonical_incremental != dict(incremental_manifest):
            raise ProvenanceError("incremental docs-only manifest is not the canonical path classification")
    if project_guidance_source:
        try:
            canonical_incremental = classify(
                incremental_files,
                event="push",
                branch="dev",
                target_sha=expected_target_sha,
                repository_ready=True,
            )
        except ClassifierError as exc:
            raise ProvenanceError("incremental project-guidance manifest cannot be reclassified") from exc
        if canonical_incremental != dict(incremental_manifest):
            raise ProvenanceError("incremental project-guidance manifest is not canonical")
    if project_guidance_runtime_source:
        try:
            canonical_incremental = classify(
                incremental_files,
                event="push",
                branch="dev",
                target_sha=expected_target_sha,
                repository_ready=True,
            )
        except ClassifierError as exc:
            raise ProvenanceError("incremental runtime-sensitive project-guidance manifest cannot be reclassified") from exc
        if canonical_incremental != dict(incremental_manifest):
            raise ProvenanceError("incremental runtime-sensitive project-guidance manifest is not canonical")
    if candidate_packaging_only and incremental_manifest.get("runtime_sensitive") is not False:
        raise ProvenanceError("candidate-packaging reconcile source is runtime-sensitive")
    if (
        not isinstance(cumulative_changed_paths, Sequence)
        or isinstance(cumulative_changed_paths, (str, bytes))
        or not cumulative_changed_paths
        or len(cumulative_changed_paths) > 10_000
        or any(not isinstance(path, str) for path in cumulative_changed_paths)
    ):
        raise ProvenanceError("cumulative changed-file list is missing or malformed")
    cumulative_set = set(cumulative_changed_paths)
    if not set(incremental_files).issubset(cumulative_set):
        raise ProvenanceError("cumulative changed-file list omits incremental target changes")
    if not isinstance(expected_target_sha, str) or SHA_RE.fullmatch(expected_target_sha) is None:
        raise ProvenanceError("target SHA is invalid")
    try:
        cumulative = classify_cumulative_baseline_paths(
            cumulative_changed_paths,
            target_sha=expected_target_sha,
        )
        validate_manifest(cumulative, expected_target_sha=expected_target_sha)
    except ClassifierError as exc:
        raise ProvenanceError(f"cumulative classifier route is unsafe: {exc}") from exc
    cumulative_files = cumulative.get("files")
    cumulative_route_files = (
        route_files_without_root_guide(cumulative_files)
        if isinstance(cumulative_files, list)
        else []
    )
    if docs_only_source:
        docs_only_cumulative = bool(
            cumulative.get("class") == "docs-only"
            and cumulative.get("expected_gates") == list(DOCS_ONLY_GATE_IDS)
            and cumulative.get("fallback") is False
            and cumulative.get("runtime_sensitive") is False
            and cumulative.get("deployable") is False
            and cumulative.get("reason") == DOCS_ONLY_REASON
            and isinstance(cumulative_files, list)
            and bool(cumulative_route_files)
            and all(isinstance(path, str) and path.startswith(DOCS_PREFIX) for path in cumulative_route_files)
        )
        if not docs_only_cumulative:
            raise ProvenanceError(
                "docs-only incremental source does not cover an exact cumulative docs-only route"
            )
        return {"manifest": cumulative, "no_op": True}
    project_guidance_no_op = bool(
        project_guidance_source
        and cumulative.get("class") == "full"
        and cumulative.get("expected_gates") == list(FULL_GATE_IDS)
        and cumulative.get("fallback") is False
        and cumulative.get("runtime_sensitive") is False
        and cumulative.get("deployable") is False
        and cumulative.get("reason") == PROJECT_GUIDANCE_REASON
        and isinstance(cumulative_files, list)
        and _is_project_guidance_only(cumulative_route_files)
    )
    project_guidance_runtime_no_op = bool(
        project_guidance_runtime_source
        and cumulative.get("class") == "full"
        and cumulative.get("expected_gates") == list(FULL_GATE_IDS)
        and cumulative.get("fallback") is False
        and cumulative.get("runtime_sensitive") is True
        and cumulative.get("deployable") is False
        and cumulative.get("reason") == PROJECT_GUIDANCE_RUNTIME_REASON
        and isinstance(cumulative_files, list)
        and _is_project_guidance_runtime_only(cumulative_route_files)
    )
    if project_guidance_no_op:
        return {"manifest": cumulative, "no_op": True}
    if project_guidance_runtime_no_op:
        return {"manifest": cumulative, "no_op": True}
    storage_recovery_no_op = bool(
        recovery_bootstrap_only
        and cumulative.get("class") == "full"
        and cumulative.get("expected_gates") == list(FULL_GATE_IDS)
        and cumulative.get("fallback") is False
        and cumulative.get("runtime_sensitive") is True
        and type(cumulative.get("deployable")) is bool
        and isinstance(cumulative_files, list)
        and any(path in STORAGE_OPERATIONS_TRIGGER_FILES for path in cumulative_route_files)
        and all(
            path in STORAGE_OPERATIONS_FILES
            or path in RECOVERY_BOOTSTRAP_FILES
            or path in RECOVERY_BOOTSTRAP_COMPANION_FILES
            or path.startswith(DOCS_PREFIX)
            for path in cumulative_route_files
        )
    )
    if cumulative.get("deployable") is True:
        if cumulative.get("fallback") is not False:
            raise ProvenanceError("cumulative deployable route unexpectedly used fallback")
        return {"manifest": cumulative, "no_op": storage_recovery_no_op}
    if (
        cumulative.get("class") == "full"
        and cumulative.get("expected_gates") == list(FULL_GATE_IDS)
        and cumulative.get("fallback") is False
        and type(cumulative.get("runtime_sensitive")) is bool
        and cumulative.get("deployable") is False
    ):
        cumulative_files = cumulative.get("files")
        if not isinstance(cumulative_files, list):
            raise ProvenanceError("cumulative non-deployable file list is malformed")
        recovery_no_op = bool(
            cumulative.get("reason") == RECOVERY_BOOTSTRAP_REASON
            and _is_recovery_bootstrap_only(cumulative_route_files)
        )
        candidate_no_op = bool(
            cumulative.get("reason") == CANDIDATE_PACKAGING_REASON
            and _is_candidate_packaging_only(cumulative_route_files)
        )
        runtime_guidance_reconcile_no_op = bool(
            cumulative.get("reason") == RECOVERY_BOOTSTRAP_REASON
            and cumulative.get("runtime_sensitive") is True
            and _is_runtime_guidance_reconcile_union(cumulative_route_files)
        )
        if storage_recovery_no_op:
            return {"manifest": cumulative, "no_op": True}
        if runtime_guidance_reconcile_no_op:
            return {"manifest": cumulative, "no_op": True}
        if recovery_no_op != candidate_no_op:
            return {"manifest": cumulative, "no_op": True}
    raise ProvenanceError("cumulative classifier route is non-deployable and not a verified reconcile no-op")


def validate_cumulative_reconcile_route(route: object) -> dict[str, bool]:
    """Validate the authenticated baseline-reconcile route families.

    A no-op is allowed only for an exact canonical source family: docs-only,
    the established storage-plus-recovery family, pure recovery-bootstrap,
    or pure candidate-packaging. A no-op never authorizes an application release.
    A real cumulative release is accepted only with every full gate and no
    fallback.
    """

    if not isinstance(route, Mapping) or set(route) != {"manifest", "no_op"}:
        raise ProvenanceError("cumulative classifier result is malformed")
    manifest = route.get("manifest")
    no_op = route.get("no_op")
    if not isinstance(manifest, Mapping) or type(no_op) is not bool:
        raise ProvenanceError("cumulative classifier route is not canonical full verification")
    docs_only_manifest = bool(
        manifest.get("class") == "docs-only"
        and manifest.get("expected_gates") == list(DOCS_ONLY_GATE_IDS)
        and manifest.get("fallback") is False
        and manifest.get("runtime_sensitive") is False
        and manifest.get("deployable") is False
        and manifest.get("reason") == DOCS_ONLY_REASON
    )
    project_guidance_manifest = bool(
        manifest.get("class") == "full"
        and manifest.get("expected_gates") == list(FULL_GATE_IDS)
        and manifest.get("fallback") is False
        and manifest.get("deployable") is False
        and isinstance(manifest.get("files"), list)
        and (
            (
                manifest.get("runtime_sensitive") is False
                and manifest.get("reason") == PROJECT_GUIDANCE_REASON
                and _is_project_guidance_only(manifest["files"])
            )
            or (
                manifest.get("runtime_sensitive") is True
                and manifest.get("reason") == PROJECT_GUIDANCE_RUNTIME_REASON
                and _is_project_guidance_runtime_only(manifest["files"])
            )
        )
    )
    full_manifest = bool(
        manifest.get("class") == "full"
        and manifest.get("expected_gates") == list(FULL_GATE_IDS)
        and manifest.get("fallback") is False
        and type(manifest.get("runtime_sensitive")) is bool
        and type(manifest.get("deployable")) is bool
    )
    if not (docs_only_manifest or full_manifest):
        raise ProvenanceError("cumulative classifier route is not a canonical reconcile route")
    if no_op:
        files = manifest.get("files")
        target_sha = manifest.get("target_sha")
        if (
            not isinstance(files, list)
            or not files
            or any(not isinstance(path, str) for path in files)
            or not isinstance(target_sha, str)
            or SHA_RE.fullmatch(target_sha) is None
        ):
            raise ProvenanceError("cumulative no-op manifest path set is malformed")
        try:
            canonical = classify(
                files,
                event="push",
                branch="dev",
                target_sha=target_sha,
                repository_ready=True,
            )
        except ClassifierError as exc:
            raise ProvenanceError("cumulative no-op manifest cannot be reclassified") from exc
        if canonical != dict(manifest):
            raise ProvenanceError("cumulative no-op manifest is not the canonical path classification")

        route_files = route_files_without_root_guide(files)

        docs_family = bool(
            docs_only_manifest
            and bool(route_files)
            and all(path.startswith(DOCS_PREFIX) for path in route_files)
        )

        recovery_family = bool(
            _is_recovery_bootstrap_only(route_files)
            and manifest.get("reason") == RECOVERY_BOOTSTRAP_REASON
            and manifest["deployable"] is False
        )
        candidate_family = bool(
            _is_candidate_packaging_only(route_files)
            and manifest.get("reason") == CANDIDATE_PACKAGING_REASON
            and manifest["runtime_sensitive"] is False
            and manifest["deployable"] is False
        )
        project_guidance_family = bool(
            project_guidance_manifest
            and (
                _is_project_guidance_only(route_files)
                or _is_project_guidance_runtime_only(route_files)
            )
        )
        project_guidance_runtime_family = bool(
            project_guidance_manifest
            and manifest["runtime_sensitive"] is True
            and _is_project_guidance_runtime_only(route_files)
        )
        runtime_guidance_reconcile_family = bool(
            manifest.get("reason") == RECOVERY_BOOTSTRAP_REASON
            and manifest.get("runtime_sensitive") is True
            and manifest.get("deployable") is False
            and _is_runtime_guidance_reconcile_union(route_files)
        )
        storage_recovery_family = bool(
            any(path in RECOVERY_BOOTSTRAP_FILES for path in route_files)
            and any(path in STORAGE_OPERATIONS_TRIGGER_FILES for path in route_files)
            and all(
                path in STORAGE_OPERATIONS_FILES
                or path in RECOVERY_BOOTSTRAP_FILES
                or path in RECOVERY_BOOTSTRAP_COMPANION_FILES
                or path.startswith(DOCS_PREFIX)
                for path in route_files
            )
            and manifest["runtime_sensitive"] is True
        )
        # The exact runtime-guidance + recovery-tooling union is the most
        # specific route. Its skill path also belongs to storage operations,
        # so generic recovery/storage predicates intentionally do not compete.
        if runtime_guidance_reconcile_family:
            no_op_families = (True,)
        else:
            no_op_families = (
                docs_family,
                recovery_family,
                candidate_family,
                storage_recovery_family,
                project_guidance_family,
            )
        if sum(no_op_families) != 1:
            raise ProvenanceError("cumulative no-op route is outside the exact authorized file families")
        return {
            "no_op": True,
            "runtime_required": (
                project_guidance_runtime_family or runtime_guidance_reconcile_family
            ),
        }
    if docs_only_manifest or project_guidance_manifest:
        raise ProvenanceError("non-deployable cumulative route cannot authorize an application release")
    if manifest["deployable"] is not True:
        raise ProvenanceError("cumulative non-no-op route is not deployable")
    files = manifest.get("files")
    target_sha = manifest.get("target_sha")
    if (
        not isinstance(files, list)
        or not files
        or any(not isinstance(path, str) for path in files)
        or not isinstance(target_sha, str)
        or SHA_RE.fullmatch(target_sha) is None
    ):
        raise ProvenanceError("cumulative deployable manifest path set is malformed")
    try:
        canonical = classify_cumulative_baseline_paths(files, target_sha=target_sha)
        validate_manifest(canonical, expected_target_sha=target_sha)
    except ClassifierError as exc:
        raise ProvenanceError("cumulative deployable manifest cannot be reclassified") from exc
    if canonical != dict(manifest):
        raise ProvenanceError("cumulative deployable manifest is not the canonical path classification")
    return {
        "no_op": False,
        "runtime_required": manifest["runtime_sensitive"] is True,
    }


def _expected_run_identity(value: object, field: str) -> str:
    if isinstance(value, str):
        return str(parse_run_id(value, field))
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value <= 0
        or value > MAX_IDENTITY_INTEGER
    ):
        raise ProvenanceError(f"{field} is invalid")
    return str(value)


def wait_for_autodeploy_completion(
    fetch_attempt: Any,
    *,
    expected_workflow_id: int,
    expected_run_id: int,
    expected_attempt: int,
    expected_target_sha: str,
    timeout_seconds: float = 120,
    poll_interval_seconds: float = 5,
) -> Mapping[str, Any]:
    """Wait boundedly for the exact auto-deploy attempt to finish successfully.

    The production caller dispatches while its parent is still running, so the
    corresponding ``workflow_run`` may briefly be queued or in progress. This
    helper only tolerates those pending states; completion requires the
    canonical API workflow path/name, exact target and attempt, repository,
    event, branch, success conclusion, and canonical run URL.
    """

    if not callable(fetch_attempt):
        raise ProvenanceError("auto-deploy attempt fetcher is invalid")
    workflow_id = _expected_run_identity(expected_workflow_id, "auto-deploy workflow id")
    run_id = _expected_run_identity(expected_run_id, "auto-deploy run id")
    attempt = _expected_run_identity(expected_attempt, "auto-deploy run attempt")
    if not isinstance(expected_target_sha, str) or SHA_RE.fullmatch(expected_target_sha) is None:
        raise ProvenanceError("auto-deploy target SHA is invalid")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or timeout_seconds <= 0
        or isinstance(poll_interval_seconds, bool)
        or not isinstance(poll_interval_seconds, (int, float))
        or poll_interval_seconds <= 0
        or timeout_seconds > 600
        or poll_interval_seconds > timeout_seconds
    ):
        raise ProvenanceError("auto-deploy completion wait bounds are invalid")

    deadline = time.monotonic() + timeout_seconds
    while True:
        run = fetch_attempt()
        if not isinstance(run, Mapping):
            raise ProvenanceError("auto-deploy attempt response is malformed")
        if (
            _expected_run_identity(run.get("id"), "auto-deploy run id") != run_id
            or _expected_run_identity(run.get("run_attempt"), "auto-deploy run attempt") != attempt
            or _expected_run_identity(run.get("workflow_id"), "auto-deploy workflow id") != workflow_id
            or run.get("path") != AUTODEPLOY_WORKFLOW_PATH
            or run.get("name") != AUTODEPLOY_WORKFLOW_NAME
            or run.get("event") != "workflow_run"
            or run.get("head_branch") != "dev"
            or run.get("head_sha") != expected_target_sha
        ):
            raise ProvenanceError("auto-deploy attempt identity is not canonical")
        validate_repository_identity(run)
        status = run.get("status")
        if status == "completed":
            if run.get("conclusion") != "success":
                raise ProvenanceError("auto-deploy attempt did not complete successfully")
            validate_workflow_run(
                {
                    "id": int(workflow_id),
                    "path": AUTODEPLOY_WORKFLOW_PATH,
                    "name": AUTODEPLOY_WORKFLOW_NAME,
                },
                run,
                expected_run_id=int(run_id),
                expected_attempt=int(attempt),
                expected_target_sha=expected_target_sha,
                expected_event="workflow_run",
                expected_branch="dev",
                expected_path=AUTODEPLOY_WORKFLOW_PATH,
                expected_name=AUTODEPLOY_WORKFLOW_NAME,
            )
            return run
        if status not in {"queued", "in_progress", "waiting", "pending", "requested"}:
            raise ProvenanceError("auto-deploy attempt state is invalid")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProvenanceError("timed out waiting for auto-deploy attempt completion")
        time.sleep(min(poll_interval_seconds, remaining))


def validate_baseline_runtime_proof(
    workflow: Mapping[str, Any],
    run: Mapping[str, Any],
    jobs: Sequence[Mapping[str, Any]],
    statuses: Sequence[Mapping[str, Any]],
    receipt: object,
    *,
    expected_target_sha: str,
    source_security_run_id: int | str,
    source_security_attempt: int | str,
    autodeploy_run_id: int | str,
    autodeploy_attempt: int | str,
    production_deploy_run_id: int | str,
    production_deploy_attempt: int | str,
    jobs_complete: bool,
    statuses_complete: bool,
    now: datetime | None = None,
) -> dict[str, object]:
    """Authenticate the exact security run proving cumulative runtime gates."""

    if not isinstance(expected_target_sha, str) or SHA_RE.fullmatch(expected_target_sha) is None:
        raise ProvenanceError("runtime proof target SHA is invalid")
    if type(jobs_complete) is not bool or not jobs_complete:
        raise ProvenanceError("runtime proof job pagination is incomplete")
    if type(statuses_complete) is not bool or not statuses_complete:
        raise ProvenanceError("runtime proof status pagination is incomplete")
    if not isinstance(jobs, Sequence) or isinstance(jobs, (str, bytes)) or len(jobs) > MAX_JOB_ROWS:
        raise ProvenanceError("runtime proof job snapshot is missing or too large")
    if not isinstance(statuses, Sequence) or isinstance(statuses, (str, bytes)) or len(statuses) > MAX_STATUS_ROWS:
        raise ProvenanceError("runtime proof status snapshot is missing or too large")

    expected = {
        "source_security_run_id": _expected_run_identity(source_security_run_id, "source security run id"),
        "source_security_run_attempt": _expected_run_identity(source_security_attempt, "source security attempt"),
        "autodeploy_run_id": _expected_run_identity(autodeploy_run_id, "auto-deploy run id"),
        "autodeploy_run_attempt": _expected_run_identity(autodeploy_attempt, "auto-deploy attempt"),
        "production_deploy_run_id": _expected_run_identity(production_deploy_run_id, "production run id"),
        "production_deploy_run_attempt": _expected_run_identity(production_deploy_attempt, "production attempt"),
    }
    if not isinstance(receipt, Mapping) or set(receipt) != BASELINE_RUNTIME_RECEIPT_KEYS:
        raise ProvenanceError("baseline runtime receipt schema is invalid")
    if (
        type(receipt.get("schema")) is not int
        or receipt.get("schema") != 1
        or receipt.get("proof_mode") != "baseline-runtime"
        or receipt.get("target_sha") != expected_target_sha
    ):
        raise ProvenanceError("baseline runtime receipt identity is invalid")
    for field, value in expected.items():
        if receipt.get(field) != value:
            raise ProvenanceError(f"baseline runtime receipt {field} does not match its parent")
    proof_run_id = _expected_run_identity(run.get("id"), "runtime proof run id")
    proof_attempt = _expected_run_identity(run.get("run_attempt"), "runtime proof attempt")
    if receipt.get("proof_run_id") != proof_run_id or receipt.get("proof_run_attempt") != proof_attempt:
        raise ProvenanceError("baseline runtime receipt is not bound to this exact proof attempt")
    if receipt.get("required_gates") != [
        "backend",
        "python-quality",
        "security",
        "migration",
        "docs",
        "web-quality",
        "web-hermetic",
        "verification-contract",
        "release-runtime",
        "release-runtime-real",
    ]:
        raise ProvenanceError("baseline runtime receipt gate list is not canonical")

    expected_title = {
        "target": expected_target_sha,
        "source_id": expected["source_security_run_id"],
        "source_attempt": expected["source_security_run_attempt"],
        "auto_id": expected["autodeploy_run_id"],
        "auto_attempt": expected["autodeploy_run_attempt"],
        "parent_id": expected["production_deploy_run_id"],
        "parent_attempt": expected["production_deploy_run_attempt"],
        "proof_id": proof_run_id,
        "proof_attempt": proof_attempt,
    }
    expected_run_name = (
        f"platform-baseline-runtime-v1:{expected_title['target']}:"
        f"s{expected_title['source_id']}.{expected_title['source_attempt']}:"
        f"a{expected_title['auto_id']}.{expected_title['auto_attempt']}:"
        f"d{expected_title['parent_id']}.{expected_title['parent_attempt']}:"
        f"r{expected_title['proof_id']}.{expected_title['proof_attempt']}"
    )

    attempt_url = validate_workflow_run(
        workflow,
        run,
        expected_run_id=int(proof_run_id),
        expected_attempt=int(proof_attempt),
        expected_target_sha=expected_target_sha,
        expected_event="workflow_dispatch",
        expected_branch="dev",
        expected_path=SECURITY_WORKFLOW_PATH,
        expected_name=SECURITY_WORKFLOW_NAME,
        expected_run_name=expected_run_name,
    )
    if run.get("path") != SECURITY_WORKFLOW_PATH:
        raise ProvenanceError("runtime proof workflow definition is not from trusted dev")
    title = run.get("display_title")
    match = BASELINE_RUNTIME_TITLE_RE.fullmatch(title) if isinstance(title, str) else None
    if match is None or match.groupdict() != expected_title:
        raise ProvenanceError("runtime proof title is not bound to its exact source and parent runs")

    marker = latest_context_status(
        statuses,
        context=BASELINE_RUNTIME_STATUS_CONTEXT,
        now=now,
        max_age=None,
    )
    validate_actions_bot_status(
        marker,
        expected_context=BASELINE_RUNTIME_STATUS_CONTEXT,
        expected_state="success",
        expected_target_url=attempt_url,
        expected_description=SECURITY_SUCCESS_DESCRIPTION,
    )
    if marker.get("target_url") != canonical_attempt_url(
        run,
        expected_run_id=int(proof_run_id),
        expected_attempt=int(proof_attempt),
    ):
        raise ProvenanceError("runtime proof status target is not the exact attempt")

    _validate_job_rows(jobs)
    jobs_by_name: dict[str, list[Mapping[str, Any]]] = {}
    for job in jobs:
        jobs_by_name.setdefault(str(job.get("name")), []).append(job)
    if not BASELINE_RUNTIME_GATE_NAMES.issubset(jobs_by_name):
        raise ProvenanceError("runtime proof workflow is missing required gate jobs")
    # The mandatory Authenticate internal baseline runtime proof job validates
    # the exact source Security run and requires every canonical source gate to
    # have succeeded. Those gate jobs may therefore be skipped in this proof
    # attempt. The two runtime gates remain required in this attempt itself.
    for name, rows in jobs_by_name.items():
        if name.startswith("Backend privileged ephemeral contour (") and name not in BASELINE_RUNTIME_GATE_NAMES:
            raise ProvenanceError("runtime proof unexpectedly expanded the skipped privileged matrix")
        if len(rows) != 1 or rows[0].get("status") != "completed":
            raise ProvenanceError("a required baseline runtime proof job is missing or duplicated")
        conclusion = rows[0].get("conclusion")
        if name in BASELINE_RUNTIME_REUSED_SOURCE_GATE_NAMES:
            if name == "Backend privileged ephemeral contour (${{ matrix.shard }})":
                if conclusion != "skipped" or rows[0].get("steps") != []:
                    raise ProvenanceError(
                        "the job-level skipped privileged matrix gate is not skipped"
                    )
            elif conclusion not in {"success", "skipped"}:
                raise ProvenanceError(
                    "a reused source gate failed instead of succeeding or being skipped"
                )
        elif conclusion != "success":
            raise ProvenanceError("a required baseline runtime proof job did not succeed")
    return {
        "attempt_url": attempt_url,
        "target_sha": expected_target_sha,
        "receipt": dict(receipt),
    }


def _attempt_identity(target_url: object) -> tuple[int, int, str]:
    if not isinstance(target_url, str):
        raise ProvenanceError("deployment status attempt URL is malformed")
    parsed = urlsplit(target_url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ProvenanceError("deployment status attempt URL is not canonical")
    match = ATTEMPT_PATH_RE.fullmatch(parsed.path)
    if match is None:
        raise ProvenanceError("deployment status attempt URL is not canonical")
    run_id = parse_run_id(match.group(1), "deployment run id")
    attempt = parse_run_id(match.group(2), "deployment run attempt")
    run_url = f"{GITHUB_SERVER_URL}/StrayForest/old_sparky/actions/runs/{run_id}"
    return run_id, attempt, run_url


def active_deployment_status_identity(
    target_url: object, release_slug: object
) -> tuple[int, int, bool]:
    """Resolve the exact active-deploy API identity from its latest status.

    New status rows point to an exact attempt URL. The sole compatibility
    exception is the historical attempt-1 bare run URL, and only when the
    root-authenticated release slug uses the old UTC-timestamp form and binds
    the same run ID. Callers must still authenticate that exact run attempt,
    job set and status before using this identity.
    """

    try:
        run_id, attempt, _run_url = _attempt_identity(target_url)
        return run_id, attempt, False
    except ProvenanceError:
        pass

    if not isinstance(target_url, str) or not isinstance(release_slug, str):
        raise ProvenanceError("legacy deployment status identity is malformed")
    parsed = urlsplit(target_url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ProvenanceError("legacy deployment status URL is not canonical")
    match = LEGACY_RUN_PATH_RE.fullmatch(parsed.path)
    slug_match = LEGACY_RELEASE_SLUG_RE.fullmatch(release_slug)
    if match is None or slug_match is None:
        raise ProvenanceError("legacy deployment status identity is not supported")
    run_id = parse_run_id(match.group(1), "legacy deployment run id")
    slug_run_id = parse_run_id(slug_match.group(1), "legacy release run id")
    if run_id != slug_run_id:
        raise ProvenanceError("legacy deployment status and release slug do not match")
    try:
        datetime.strptime(slug_match.group(2), "%Y%m%dT%H%M%SZ")
    except ValueError as exc:
        raise ProvenanceError("legacy release slug timestamp is invalid") from exc
    return run_id, 1, True


def validate_active_baseline(
    baseline: object,
    workflow: Mapping[str, Any],
    run: Mapping[str, Any],
    jobs: Sequence[Mapping[str, Any]],
    statuses: Sequence[Mapping[str, Any]],
    *,
    expected_target_sha: str,
    current_dev_sha: str,
    first_parent_shas: Sequence[str],
    statuses_complete: bool,
    jobs_complete: bool,
    latest_run: Mapping[str, Any] | None = None,
    p12_predecessor_proof_raw: str | None = None,
    p12_recovery_binding: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    """Authenticate the active release SHA and its ancestry to the target.

    ``baseline`` must be the exact tuple emitted by the immutable host reader.
    The API snapshots must come from complete bounded requests; in particular,
    ``statuses_complete`` and ``jobs_complete`` may be true only after their
    respective pagination reaches its end.
    The active SHA is eligible only when it is on the target's first-parent
    chain and its latest deployment status still points to the exact successful
    workflow attempt. There is no age-only expiry: live host identity is the
    freshness check, while status timestamps remain strict and non-future.
    """

    baseline_row = _validate_baseline(baseline)
    if not isinstance(expected_target_sha, str) or SHA_RE.fullmatch(expected_target_sha) is None:
        raise ProvenanceError("target SHA is invalid")
    if not isinstance(current_dev_sha, str) or SHA_RE.fullmatch(current_dev_sha) is None:
        raise ProvenanceError("current dev SHA is invalid")
    if current_dev_sha != expected_target_sha:
        raise ProvenanceError("target is not the current dev head")
    if type(statuses_complete) is not bool or not statuses_complete:
        raise ProvenanceError("deployment status pagination is incomplete")
    if type(jobs_complete) is not bool or not jobs_complete:
        raise ProvenanceError("deployment job pagination is incomplete")
    if (
        not isinstance(statuses, Sequence)
        or isinstance(statuses, (str, bytes))
        or len(statuses) > MAX_STATUS_ROWS
    ):
        raise ProvenanceError("deployment status snapshot is missing or too large")
    if (
        not isinstance(jobs, Sequence)
        or isinstance(jobs, (str, bytes))
        or len(jobs) > MAX_JOB_ROWS
    ):
        raise ProvenanceError("deployment job snapshot is missing or too large")
    if (
        not isinstance(first_parent_shas, Sequence)
        or isinstance(first_parent_shas, (str, bytes))
        or not first_parent_shas
        or len(first_parent_shas) > MAX_FIRST_PARENT_COMMITS
    ):
        raise ProvenanceError("first-parent history is missing or too large")
    if any(not isinstance(sha, str) or SHA_RE.fullmatch(sha) is None for sha in first_parent_shas):
        raise ProvenanceError("first-parent history contains an invalid SHA")
    if len(set(first_parent_shas)) != len(first_parent_shas):
        raise ProvenanceError("first-parent history is ambiguous")
    if first_parent_shas[0] != expected_target_sha:
        raise ProvenanceError("first-parent history does not start at the target")
    if baseline_row["source_sha"] not in first_parent_shas:
        raise ProvenanceError("active release is not a first-parent ancestor of the target")

    marker = latest_context_status(
        statuses,
        context=DEPLOY_STATUS_CONTEXT,
        now=now,
        max_age=None,
    )
    predecessor_kind = "ordinary"
    slug_match = re.fullmatch(r"gha-([1-9][0-9]{0,31})-[1-9][0-9]{0,31}-[0-9a-f]{12}", str(baseline_row.get("release_slug", "")))
    if (
        baseline_row.get("source_sha") == "58834e2eb0c37330e61b5fdab78aac9f7a1d539e"
        or baseline_row.get("release_slug") == "gha-49951423152-1-58834e2eb0c3"
        or (slug_match is not None and slug_match.group(1) == "49951423152")
    ):
        predecessor_kind = classify_p12_predecessor(baseline_row)
    run_id, attempt, is_legacy_bare_url = active_deployment_status_identity(
        marker.get("target_url"), baseline_row["release_slug"]
    )
    if is_legacy_bare_url:
        if not isinstance(latest_run, Mapping):
            raise ProvenanceError("legacy deployment latest run metadata is missing")
        validate_workflow_run(
            workflow,
            latest_run,
            expected_run_id=run_id,
            expected_attempt=1,
            expected_target_sha=str(baseline_row["source_sha"]),
            expected_event="workflow_dispatch",
            expected_branch="dev",
            expected_path=DEPLOY_WORKFLOW_PATH,
            expected_name=DEPLOY_WORKFLOW_NAME,
            expected_run_name=DEPLOY_WORKFLOW_NAME,
        )
    marker_statuses: Sequence[Mapping[str, Any]] = statuses
    if is_legacy_bare_url:
        attempt_url = f"{GITHUB_SERVER_URL}/StrayForest/old_sparky/actions/runs/{run_id}/attempts/1"
        marker_statuses = [
            ({**status, "target_url": attempt_url} if status is marker else status)
            for status in statuses
        ]
        if sum(status is marker for status in statuses) != 1:
            raise ProvenanceError("legacy deployment marker identity is ambiguous")
    else:
        attempt_url = f"{GITHUB_SERVER_URL}/StrayForest/old_sparky/actions/runs/{run_id}/attempts/{attempt}"
    if predecessor_kind == "p12":
        if is_legacy_bare_url:
            raise ProvenanceError("P12 deployment status must identify its exact workflow attempt")
        attempt_url = validate_p12_deployment_marker(
            workflow,
            run,
            {"total_count": len(jobs), "jobs": list(jobs)},
            marker_statuses,
        )
        try:
            proof = validate_p12_predecessor_proof(
                p12_predecessor_proof_raw or "",
                baseline_row,
                target_sha=expected_target_sha,
                first_parent_shas=first_parent_shas,
                expected_recovery_binding=p12_recovery_binding or {},
            )
        except (TypeError, ValueError) as exc:
            raise ProvenanceError("exact P12 recovered-baseline proof is missing or invalid") from exc
        if proof.get("deploy_attempt_url") != attempt_url:
            raise ProvenanceError("P12 recovered-baseline proof does not bind the failed deployment attempt")
        return {
            "baseline": dict(baseline_row),
            "deployment_attempt_url": attempt_url,
            "target_sha": expected_target_sha,
            "predecessor_kind": "p12-recovered",
            "deployment_workflow_conclusion": "failure",
        }
    run_url = f"{GITHUB_SERVER_URL}/StrayForest/old_sparky/actions/runs/{run_id}"
    attempt_url = validate_deployment_marker(
        workflow,
        run,
        jobs,
        marker_statuses,
        expected_run_id=run_id,
        expected_attempt=attempt,
        expected_target_sha=str(baseline_row["source_sha"]),
        expected_run_url=run_url,
        now=now,
        max_age=None,
    )
    return {
        "baseline": dict(baseline_row),
        "deployment_attempt_url": attempt_url,
        "target_sha": expected_target_sha,
    }
