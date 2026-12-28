#!/usr/bin/env python3
"""Classify a repository change for the deterministic platform CI router.

The classifier is deliberately conservative.  Only a complete, explicit list
of files under ``platform/docs`` is allowed to use the docs-only route. A
separate closed project-guidance route receives full deterministic verification
without production authority. Any missing repository state, unknown event/path,
malformed input or merge queue event falls back to the full suite and is never
deployable.

The JSON manifest is an artifact contract between the security workflow and
the production workflows.  Its digest covers every decision-bearing field so
that a downstream workflow cannot silently broaden a route.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterable, Mapping, Sequence

try:  # Imported as ``tools.platform_ci_classifier`` in the contract tests.
    from .platform_workflow_provenance import (
        parse_run_id,
        validate_security_marker,
    )
except ImportError:  # Executed directly by the runner-side classifier.
    from platform_workflow_provenance import (  # type: ignore[no-redef]
        parse_run_id,
        validate_security_marker,
    )


MANIFEST_SCHEMA = 1
MANIFEST_VERSION = 1
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SECURITY_WORKFLOW_PATH = ".github/workflows/platform-security.yml"
SECURITY_WORKFLOW_NAME = "Platform security and build"
MAX_OUTPUT_VALUE_LENGTH = 512

FULL_GATE_IDS: tuple[str, ...] = (
    "backend",
    "python-quality",
    "security",
    "migration",
    "docs",
    "web-quality",
    "web-hermetic",
    "verification-contract",
)
DOCS_ONLY_GATE_IDS: tuple[str, ...] = ("docs", "verification-contract")
WEB_PR_GATE_IDS: tuple[str, ...] = (
    "python-quality",
    "security",
    "docs",
    "web-quality",
    "web-hermetic",
    "verification-contract",
)
WEB_PR_PREFIX = "platform/apps/platform_web/"
WEB_PR_REASON = "same-repository web-only PR uses web owner gates; merged dev still requires full CI"
DOCS_ONLY_REASON = "strict platform/docs-only change"
OUT_OF_SCOPE_GATE_IDS: tuple[str, ...] = ("verification-contract",)
KNOWN_EVENTS = frozenset({"pull_request", "push", "merge_group", "workflow_dispatch"})
TOURNAMENT_LIFECYCLE_PROFILE_PATH = "platform/performance/profiles/tournament-lifecycle-10k-v1.json"

# Runtime-sensitive changes retain the normal full route, but also enable the
# root-owned release-runtime fixture gate in the verification job.  Keeping
# this list exact prevents a docs or ordinary application change from paying
# for the privileged builder regression while ensuring the builder, guard,
# install/validator contracts and their hermetic test cannot bypass it.
RUNTIME_SENSITIVE_FILES = frozenset(
    {
        TOURNAMENT_LIFECYCLE_PROFILE_PATH,
        "platform/tools/platform_build_live_qa_runtime.py",
        "platform/tools/platform_build_release.sh",
        "platform/tools/platform_live_qa_guard.py",
        "platform/tools/platform_live_qa_machine_lock.py",
        "platform/tools/platform_live_qa_runtime_install.py",
        # The live browser wrapper invokes this immutable runtime helper;
        # changing it must install through the runtime-sensitive release path.
        "platform/apps/platform_web/tests/support/live-engine-preflight.cjs",
        # Settings selects the dotenv source for every active app process. A
        # change must be exercised by the existing release runtime fixture.
        "platform/python_packages/platform_infra/config.py",
        # The public live-launch workflow passes validated inputs as argv to
        # this release-managed root entrypoint; changes require the active app
        # release to install the corrected trusted helper.
        "platform/tools/platform_live_launch_trusted.sh",
        "platform/tools/platform_validate_release_artifact.py",
        # The external-load workflow invokes this from the active app release;
        # changing its cleanup behavior requires a matching app deployment.
        "platform/tools/platform_workflow_remote_dispatch.py",
        # This supervisor selects and applies production runtime profiles. A
        # change must pass through a deployable full route so AUTO builds and
        # installs the exact target release instead of reconciling as a no-op.
        "platform/tools/platform_production_deploy_supervisor.sh",
        "platform/tools/platform_run_alembic.sh",
        "platform/tools/platform_runtime_common.sh",
        "platform/tests/test_platform_release_build_contract.py",
        "platform/tests/test_platform_live_qa_guard.py",
        "platform/tests/test_platform_live_qa_runtime_install.py",
        "platform/tests/test_platform_validate_release_artifact.py",
        # Recovery-deploy authenticates the failed report marker and opens a
        # narrowly scoped production mode. It must receive the trusted
        # runtime fixture gate on the new target before that mode can deploy.
        ".github/workflows/platform-production-deploy.yml",
        "platform/tools/platform_workflow_provenance.py",
        "platform/tools/platform_deploy_baseline.py",
        "platform/tools/platform_production_classifier_artifact.py",
        "platform/tests/test_platform_workflow_provenance.py",
        "platform/tests/test_platform_recovery_workflow_caller.py",
        ".github/workflows/platform-production-storage-diagnostics.yml",
        ".github/workflows/platform-production-storage-maintenance.yml",
        ".agents/skills/platform-storage-retention/SKILL.md",
        # Service recovery embeds this exact bounded controller in a
        # no-checkout secret workflow. Its source, workflow and contract test
        # need the exact-target runtime fixture gate. The classifier itself
        # retains its existing candidate-packaging route contract.
        ".github/workflows/platform-production-service-recovery.yml",
        "platform/tools/platform_api_worker_service_recovery.py",
        "platform/tests/test_platform_service_recovery_workflow.py",
    }
)

# These paths are intentionally narrow.  The repository guide declares these
# trees outside the active platform, so they receive a repository-contract
# check but can never authorize a production release.
OUT_OF_SCOPE_EXACT = frozenset(
    {
        ".gitignore",
        ".gitattributes",
        "AGENTS.md",
        "LICENSE",
        "README.md",
    }
)
OUT_OF_SCOPE_PREFIXES = (
    ".agents/",
    ".codex/",
    "oldsparky_app/",
    "oldsparky_core/",
    "tests/",
    "tools/",
)
FULL_PREFIXES = (".github/", "platform/")
DOCS_PREFIX = "platform/docs/"
PROJECT_GUIDANCE_FILES = frozenset(
    {
        "AGENTS.md",
        "platform/AGENTS.md",
        "platform/apps/platform_draft/AGENTS.md",
        "platform/apps/platform_web/AGENTS.md",
        ".agents/skills/code-cleanup-after-changes/SKILL.md",
        ".agents/skills/code-cleanup-after-changes/agents/openai.yaml",
        ".agents/skills/deadlock-backend-production/SKILL.md",
        ".agents/skills/deadlock-workflow-guardrails/SKILL.md",
        ".agents/skills/deadlock-workflow-guardrails/references/invariants.md",
        ".agents/skills/frontend-ux-polish/SKILL.md",
        ".agents/skills/openai-knowledge/SKILL.md",
        ".agents/skills/platform-code-change-verification/SKILL.md",
        ".agents/skills/platform-documentation-maintenance/SKILL.md",
        ".agents/skills/platform-documentation-maintenance/agents/openai.yaml",
        ".agents/skills/platform-implementation-strategy/SKILL.md",
        ".agents/skills/platform-launch-qa/SKILL.md",
        ".agents/skills/platform-launch-qa/references/checklist.md",
        ".agents/skills/platform-performance-monitoring/SKILL.md",
        ".agents/skills/platform-performance-monitoring/agents/openai.yaml",
        ".agents/skills/platform-storage-retention/agents/openai.yaml",
        ".agents/skills/release-handoff-summary/SKILL.md",
        ".agents/skills/release-handoff-summary/references/template.md",
        "platform/performance/README.md",
        "platform/performance/proposed-authenticated-html-ttfb-root-render-flush-2026-09-09.md",
        # Exact rename sources surfaced by the no-renames first-parent
        # baseline extractor; these historical evidence files were renamed
        # under platform/docs/archive or proposed-*.
        "platform/performance/active-authenticated-html-ttfb-root-render-flush-2026-09-09.md",
        "platform/performance/active-stage-request-2026-09-06.md",
    }
)
PROJECT_GUIDANCE_REASON = (
    "project guidance change requires full verification and is non-deployable"
)
PROJECT_GUIDANCE_RUNTIME_REASON = (
    "runtime-sensitive project guidance change requires full verification and is non-deployable"
)
PROJECT_GUIDANCE_RUNTIME_FILES = frozenset(
    {".agents/skills/platform-storage-retention/SKILL.md"}
)

# Trusted build-only companion packages receive the complete deterministic CI
# suite without turning a successful ``dev`` push into a production release.
# Keep non-doc paths explicit so a new helper or workflow requires a deliberate
# review of its production authority.
HOST_TOOLS_PROVISIONING_FILES = frozenset(
    {
        # C source changes the trusted release/routing controller. It is
        # deliberately a no-runtime CI route: P separately pins and activates
        # this immutable source after its production workflow is ready.
        "platform/tools/platform_host_tools_bundle.py",
        "platform/tools/platform_host_tools_installed_check.py",
        "platform/tools/platform_host_tools_pin.py",
        "platform/tools/platform_host_tools_provision_operator.py",
        "platform/tools/platform_install_nginx.py",
        "platform/tools/platform_install_logging.sh",
        "platform/tools/platform_install_systemd_units.sh",
        "platform/tools/platform_maintenance_failure_evidence.py",
        "platform/tools/platform_prepare_service_user.sh",
        "platform/tools/platform_production_deploy_supervisor.sh",
        "platform/tools/platform_recovery_bootstrap.py",
        "platform/tools/platform_release_deploy.sh",
        "platform/tools/platform_release_preflight.sh",
        "platform/tools/platform_release_restore_runtime.sh",
        "platform/tools/platform_release_rollback.sh",
        "platform/tools/platform_run_alembic.sh",
        "platform/tools/platform_runtime_common.sh",
        "platform/tools/platform_validate_release_artifact.py",
        "platform/tools/platform_release_systemd_state.py",
        "platform/tools/platform_release_timing.py",
        "platform/tools/platform_release_transaction.py",
        "platform/tools/platform_recover_pending.sh",
        "platform/tools/platform_live_qa_runtime_install.py",
        "platform/tools/platform_workflow_input_guard.py",
        "platform/tools/platform_workflow_remote_dispatch.py",
        "platform/tools/platform_ci_classifier.py",
        "platform/tools/platform_deploy_baseline.py",
        "platform/tools/platform_production_classifier_artifact.py",
        "platform/tools/platform_nginx_public_gate.py",
        "platform/tools/platform_candidate_host_smoke.py",
        "platform/tools/platform_candidate_acceptance_receipt.py",
        "platform/tools/platform_deploy_smoke_impl.py",
        "platform/tools/platform_test_catalog.py",
        "platform/tools/platform_verify.py",
        "platform/tools/platform_verify_contract.py",
        "platform/apps/platform_web/tests/smoke/auth-lifecycle-e2e.spec.ts",
        "platform/tests/test_platform_host_tools_bundle.py",
        "platform/tests/test_platform_release_systemd_state.py",
        "platform/tests/test_platform_candidate_workflow_contract.py",
        "platform/tests/test_platform_secret_job_isolation.py",
        "platform/tests/test_platform_storage_maintenance.py",
        "platform/tests/test_platform_recovery_bootstrap.py",
        "platform/tests/test_platform_release_build_contract.py",
        "platform/tests/test_platform_validate_release_artifact.py",
        "platform/tests/test_platform_release_capture_probe.py",
        "platform/tests/test_platform_release_recovery_boundaries.py",
        "platform/tests/test_platform_verification_contract.py",
        "platform/tests/test_platform_ci_classifier.py",
        "platform/tests/test_platform_workflow_provenance.py",
        "platform/tests/test_platform_candidate_release_gate_transaction.py",
        "platform/tests/test_platform_candidate_deploy_lifecycle.py",
        "platform/tests/test_platform_deploy_smoke.py",
        "platform/tests/test_platform_candidate_nginx_rendered_integration.py",
        "platform/tests/test_platform_nginx_public_gate.py",
        "platform/tests/test_platform_candidate_acceptance_receipt.py",
        "platform/tests/test_platform_candidate_rollback_lifecycle.py",
        "platform/tests/test_platform_install_nginx.py",
        "platform/tests/test_platform_live_qa_runtime_install.py",
        "platform/tests/test_platform_live_qa_wrappers.py",
        "platform/tests/test_platform_release_audit_hardening.py",
        "platform/tests/test_platform_release_venv_rollback.py",
        "platform/tests/test_platform_remote_workflow_guards.py",
        ".github/actions/platform-release-build/action.yml",
        ".github/workflows/platform-production-autodeploy.yml",
        ".github/workflows/platform-production-backup.yml",
        ".github/workflows/platform-production-deploy.yml",
        ".github/workflows/platform-security.yml",
        ".github/attestations/actionlint-1.7.12-linux-amd64.jsonl",
        ".github/attestations/sigstore-trusted-root.jsonl",
        ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
        ".github/workflows/platform-production-release-recover.yml",
        "platform/tests/test_platform_backup_probe_workflow_contract.py",
        "platform/tests/test_platform_recovery_workflow_caller.py",
    }
)
HOST_TOOLS_PROVENANCE_COMPANION_FILES = frozenset(
    {
        ".github/actions/platform-release-build/action.yml",
        ".github/workflows/platform-production-autodeploy.yml",
        ".github/workflows/platform-production-backup.yml",
        ".github/workflows/platform-production-deploy.yml",
        "platform/tests/test_platform_backup_probe_workflow_contract.py",
        "platform/tests/test_platform_recovery_workflow_caller.py",
        ".github/attestations/actionlint-1.7.12-linux-amd64.jsonl",
        ".github/attestations/sigstore-trusted-root.jsonl",
    }
)

# This exact evidence-only publisher may accompany a C source range, but it is
# not installed as part of the host-tools generation. It does not qualify as a
# C route by itself; a range must also contain an existing host-tools source
# member. Keep the workflow in RECOVERY_BOOTSTRAP_FILES for its standalone
# recovery-publisher route.
HOST_TOOLS_C_ROUTE_COMPANION_FILES = frozenset(
    {".github/workflows/platform-production-recovery-bootstrap-publish.yml"}
)
# The P12 installed-generation fixture also verifies the C2 release controller
# closure. It remains a recovery-bootstrap path on its own and is admitted to
# the C2 route only beside one of these exact pinned generation source files.
HOST_TOOLS_C2_CLOSURE_TRIGGER_FILES = frozenset(
    {
        "platform/tools/platform_release_deploy.sh",
        "platform/tools/platform_release_systemd_state.py",
    }
)
HOST_TOOLS_C2_TEST_COMPANION_FILES = frozenset(
    {"platform/tests/test_platform_p12_installed_tools.py"}
)
HOST_TOOLS_C_LOCK_COMPANION_PATH = "platform/apps/platform_web/package-lock.json"
HOST_TOOLS_C_LOCK_COMPANION_FILES = frozenset(
    {HOST_TOOLS_C_LOCK_COMPANION_PATH}
)

# The first PR proves the change without installing a new generation. Keep
# the protected paths and companion set independent of the wider push route.
HOST_TOOLS_C_PR_REQUIRED = frozenset({
    "platform/tools/platform_release_systemd_state.py",
    "platform/tools/platform_workflow_input_guard.py",
    "platform/tools/platform_workflow_remote_dispatch.py",
    "platform/tests/test_platform_release_systemd_state.py",
    "platform/tests/test_platform_remote_workflow_guards.py",
})
HOST_TOOLS_C_PR_COMPANIONS = frozenset({
    "platform/tests/test_platform_host_tools_bundle.py",
    "platform/tests/test_platform_p12_installed_tools.py",
    "platform/docs/adr/production-host-tools-provisioning.md",
    "platform/docs/deployment-runbook.md",
    "platform/docs/test-suite-governance.md",
    "platform/docs/operations-runbook.md",
    "platform/docs/performance-external-load-safety.md",
})
# Parser and deployment smoke proofs each require their exact set with no companions.
HOST_TOOLS_C_PR_SYSTEMD = frozenset({
    "platform/tools/platform_release_systemd_state.py",
    "platform/tests/test_platform_release_systemd_state.py",
    "platform/docs/deployment-runbook.md",
})
HOST_TOOLS_C_PR_DEPLOY_SMOKE = frozenset({
    "platform/tools/platform_deploy_smoke_impl.py",
    "platform/tests/test_platform_deploy_smoke.py",
    "platform/tools/platform_test_catalog.py",
    "platform/docs/deployment-runbook.md",
})
HOST_TOOLS_C_PR_PROOF = frozenset({
    ".github/workflows/platform-security.yml",
    ".github/workflows/platform-host-tools-candidate.yml",
    "platform/tools/platform_ci_classifier.py",
    "platform/tools/platform_host_tools_candidate.py",
    "platform/tools/platform_verify_contract.py",
    "platform/tests/test_platform_ci_classifier.py",
    "platform/tests/test_platform_host_tools_bundle.py",
    "platform/docs/adr/production-host-tools-provisioning.md",
})

CANDIDATE_PACKAGING_FILES = frozenset(
    {
        ".github/workflows/platform-host-tools-candidate.yml",
        ".github/workflows/platform-codex-archive-retention-build.yml",
        ".github/workflows/platform-production-autodeploy.yml",
        ".github/workflows/platform-security.yml",
        "platform/tests/test_platform_ci_classifier.py",
        "platform/tools/platform_host_tools_candidate.py",
        "platform/tools/platform_ci_classifier.py",
        "platform/tests/test_platform_host_tools_bundle.py",
        "platform/tools/platform_test_catalog.py",
        "platform/tools/platform_verify_contract.py",
        "platform/tools/codex_archive_retention/__init__.py",
        "platform/tools/codex_archive_retention/cleanup.py",
        "platform/tools/codex_archive_retention/capture_pr_association.py",
        "platform/tools/codex_archive_retention/verify_artifact.py",
        "platform/tools/codex_archive_retention/codex-source.lock.json",
        "platform/tools/codex_archive_retention/codex-archive-retention.service",
        "platform/tools/codex_archive_retention/codex-archive-retention.timer",
        "platform/tools/codex_archive_retention/patches/codex-0.166.0.patch",
        "platform/tests/test_platform_codex_archive_retention.py",
    }
)
CANDIDATE_PACKAGING_REASON = (
    "trusted candidate-packaging change requires full verification and is non-deployable"
)

# The orchestrator control plane shipped as a closed guidance+tooling family.
# It is admitted to the existing non-deployable candidate route so cumulative
# baseline reconciliation can prove a no-op. Keep this separate from
# CANDIDATE_PACKAGING_FILES: those paths also define the native artifact
# packaging boundary. A future control-plane path must be reviewed here
# explicitly, and unrelated or mixed application paths remain fallback.
ORCHESTRATOR_CONTROL_PLANE_GUIDANCE_FILES = frozenset(
    {
        ".codex/agents/executor.toml",
        ".codex/agents/frontend-reviewer.toml",
        ".codex/agents/orchestrator.toml",
        ".codex/agents/platform-explorer.toml",
        ".codex/agents/platform-qa-reviewer.toml",
        ".codex/agents/release-safety-reviewer.toml",
        ".codex/config.toml",
        ".codex/orchestrator-policy.toml",
    }
)
ORCHESTRATOR_CONTROL_PLANE_TOOL_FILES = frozenset(
    {
        "platform/tools/platform_docs_check.py",
        "platform/tools/platform_verify.py",
        "platform/tools/platform_orchestrator.py",
        "platform/tools/platform_orchestrator_branches.py",
        "platform/tools/platform_orchestrator_metrics.py",
        "platform/tools/platform_orchestrator_policy.py",
        "platform/tools/platform_orchestrator_state.py",
        "platform/tools/platform_orchestrator_tasks.py",
        "platform/tests/test_platform_orchestrator.py",
        "platform/tests/test_platform_orchestrator_branches.py",
        "platform/tests/test_platform_orchestrator_metrics.py",
        "platform/tests/test_platform_orchestrator_policy.py",
        "platform/tests/test_platform_orchestrator_state.py",
        "platform/tests/test_platform_orchestrator_tasks.py",
        "platform/tests/test_platform_verification_contract.py",
    }
)
ORCHESTRATOR_CONTROL_PLANE_CLASSIFIER_COMPANION_FILES = frozenset(
    {
        "platform/tools/platform_ci_classifier.py",
        "platform/tests/test_platform_ci_classifier.py",
    }
)

LIVE_QA_RUNTIME_C_FILES = frozenset(
    {
        "platform/tools/platform_live_qa_runtime_install.py",
        "platform/tests/test_platform_live_qa_runtime_install.py",
    }
)
# The immutable host-tools generation owns the artifact-bound LiveQA capacity
# admission helper. Keep its narrow preflight-only C correction paired with
# that helper's contract test; changing the installer alone remains runtime-
# sensitive and deployable through the normal application route.
LIVE_QA_RUNTIME_PREFLIGHT_C_RANGE = frozenset(
    {
        "platform/tools/platform_live_qa_runtime_install.py",
        "platform/tests/test_platform_live_qa_runtime_install.py",
    }
)
# These C-owned tests exercise the installer through immutable host tooling,
# but changing a test module does not change the deployed runtime source. Keep
# this set exact so a test-only C correction remains on the full, non-runtime
# host-tools route while the installer source itself stays runtime-sensitive.
HOST_TOOLS_RUNTIME_TEST_FILES = frozenset(
    {
        "platform/tests/test_platform_live_qa_runtime_install.py",
    }
)
HOST_TOOLS_FLAT_ALEMBIC_HELPER_FILES = frozenset(
    {
        "platform/tools/platform_run_alembic.sh",
        "platform/tools/platform_runtime_common.sh",
    }
)
HOST_TOOLS_FLAT_ALEMBIC_C_RANGE = HOST_TOOLS_FLAT_ALEMBIC_HELPER_FILES | {
    "platform/tools/platform_release_deploy.sh"
}
C_RUNTIME_ENTRYPOINTS = frozenset(
    {
        # Immutable C release controllers may pair with the LiveQA helper for
        # receipt-bound retained-install recovery or normal rollback. This is
        # not a general exemption for app or unrelated runtime changes.
        "platform/tools/platform_release_deploy.sh",
        "platform/tools/platform_release_rollback.sh",
        "platform/tools/platform_recover_pending.sh",
        "platform/tools/platform_release_restore_runtime.sh",
        "platform/tools/platform_recovery_bootstrap.py",
    }
)

# Recovery-bootstrap changes are intentionally a full-CI route with no
# production authority. Keep this set closed: adding a recovery helper, owner
# runbook, workflow or contract file requires an explicit classifier review.
# Other docs may accompany the set without changing its route. An
# application/runtime path mixed into the set remains an ordinary deployable
# full route.
RECOVERY_BOOTSTRAP_FILES = frozenset(
    {
        ".github/workflows/platform-production-recovery-bootstrap-build.yml",
        ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
        ".github/workflows/platform-production-retained-load-abort.yml",
        ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
        ".github/workflows/platform-production-deploy.yml",
        ".github/workflows/platform-production-release-abort.yml",
        ".github/workflows/platform-production-release-recover.yml",
        ".github/workflows/platform-production-autodeploy.yml",
        ".github/workflows/platform-liveqa-payload-repair.yml",
        "platform/tools/platform_recovery_bootstrap.py",
        "platform/tools/platform_live_qa_payload_bytecode_repair.py",
        # This production route owner must use full-gate authenticated
        # reconciliation when its policy changes; a docs-only no-backup run
        # cannot safely absorb an earlier unreconciled full-gate range.
        "platform/docs/deployment-runbook.md",
        "platform/tools/platform_abort_retained_load.py",
        "platform/tools/platform_noop_source_binding.py",
        "platform/tools/platform_ssr_capacity_diagnostic.py",
        "platform/tools/platform_cpu_diagnostic_pair.py",
        "platform/performance/README.md",
        "platform/tools/platform_release_capture_probe.py",
        "platform/tools/platform_release_active_artifact_proof.py",
        "platform/tools/platform_maintenance_failure_evidence.py",
        "platform/tools/platform_decrypt_maintenance_evidence.py",
        "platform/tools/platform_tournament_list_read_model_recovery.py",
        "platform/alembic/env.py",
        "platform/tools/platform_abort_retained_only.sh",
        "platform/tools/platform_release_lock.sh",
        "platform/tools/platform_release_deploy.sh",
        "platform/tools/platform_release_preflight.sh",
        "platform/tools/platform_install_systemd_units.sh",
        "platform/tools/platform_install_logging.sh",
        "platform/tools/platform_install_nginx.py",
        "platform/tools/platform_release_restore_runtime.sh",
        "platform/tools/platform_update_cloudflare_ips.py",
        "platform/tools/platform_deploy_smoke_impl.py",
        "platform/tools/platform_validate_edge_policy.py",
        "platform/tools/platform_health_monitor.py",
        "platform/tools/platform_release_rollback.sh",
        "platform/tools/platform_release_systemd_state.py",
        "platform/tools/platform_recover_pending.sh",
        "platform/tools/platform_release_systemd_sidecar_disposition.py",
        "platform/tools/platform_p12_sidecar_disposition.py",
        "platform/tools/platform_p12_predecessor_attestation.py",
        "platform/tools/platform_release_retention.py",
        "platform/tools/platform_release_transaction.py",
        "platform/tools/platform_run_alembic.sh",
        "platform/tests/test_platform_recovery_bootstrap.py",
        "platform/tests/test_platform_p12_sidecar_disposition.py",
        "platform/tests/test_platform_p12_installed_tools.py",
        "platform/tests/test_platform_cpu_profile.py",
        "platform/tests/test_platform_backup_probe_workflow_contract.py",
        "platform/tests/test_platform_verification_contract.py",
        "platform/tests/test_platform_noop_source_binding.py",
        "platform/tests/test_platform_db.py",
        "platform/tests/test_platform_release_audit_hardening.py",
        "platform/tests/test_platform_secret_artifact_boundary.py",
        "platform/tests/test_platform_evidence_privacy.py",
        "platform/tests/test_platform_release_build_contract.py",
        "platform/tests/test_platform_release_recovery_boundaries.py",
        "platform/tests/test_platform_release_retention.py",
        "platform/tests/test_platform_storage_maintenance.py",
        "platform/tests/test_platform_release_systemd_state.py",
        "platform/tests/test_platform_release_venv_rollback.py",
        "platform/tests/test_platform_live_qa_guard.py",
        "platform/tests/test_platform_live_qa_runtime_install.py",
        "platform/tests/test_platform_live_qa_wrappers.py",
        "platform/tests/test_platform_ssh_host_key_scan.py",
        "platform/tests/test_platform_release_build_diagnostics.py",
        "platform/tools/platform_baseline_runtime_proof.py",
        "platform/tools/platform_workflow_provenance.py",
        "platform/tools/platform_verify_contract.py",
        "platform/tools/platform_test_catalog.py",
        "platform/tools/platform_workflow_input_guard.py",
        "platform/tools/platform_host_tools_bundle.py",
        "platform/tools/platform_validate_release_artifact.py",
        "platform/tests/test_platform_host_tools_bundle.py",
        "platform/tests/test_platform_workflow_provenance.py",
        "platform/tests/test_platform_recovery_workflow_caller.py",
        "platform/tests/test_platform_cloudflare_ips.py",
        "platform/docs/adr/production-host-tools-provisioning.md",
        "platform/python_packages/platform_infra/db.py",
        "platform/tests/test_platform_install_nginx.py",
        "platform/contracts/host_tools_pin.json",
        "platform/deploy/systemd/deadlock-cloudflare-ips.service",
        "platform/deploy/systemd/deadlock-health-monitor.service",
    }
)
RECOVERY_BOOTSTRAP_COMPANION_FILES = frozenset(
    {
        # The canonical route policy and its contract test accompany a concrete
        # recovery-bootstrap trigger, but neither file triggers this route by
        # itself. A classifier-only edit keeps its existing packaging route.
        "platform/tools/platform_ci_classifier.py",
        "platform/tests/test_platform_ci_classifier.py",
        # These immutable receipt/gate verifiers are packed as recovery
        # dependencies for the P12 incident action; changes to them alone
        # retain their existing candidate-packaging route.
        "platform/tools/platform_candidate_acceptance_receipt.py",
        "platform/tools/platform_nginx_public_gate.py",
        # Baseline reconciliation consumes the P12 recovered-predecessor
        # proof on the runner; it is not installed into the recovery bundle.
        "platform/tools/platform_deploy_baseline.py",
        "platform/tools/platform_production_classifier_artifact.py",
        "platform/tests/test_platform_candidate_workflow_contract.py",
        # Impact output adds focused guidance for the signed P12 recovery
        # workflow; this CI-only advisory accompanies recovery changes but
        # cannot trigger a recovery bundle by itself.
        "platform/tools/platform_verify.py",
        # A storage-retention skill edit can accompany recovery changes, but a
        # skill-only edit remains owned by the storage-operations route.
        ".agents/skills/platform-storage-retention/SKILL.md",
    }
)
RECOVERY_BOOTSTRAP_REASON = (
    "retained-release recovery-bootstrap change requires full verification and is non-deployable"
)

# Storage operations are production-capable operator workflows, but source
# updates to those workflows must not authorize either an app deployment or a
# recovery-baseline action.  Keep the route family closed and require one of
# the two workflow entrypoints as its trigger; shared classifier/AUTO control
# files are allowed only when a storage workflow is part of the same range.
STORAGE_OPERATIONS_WORKFLOW_FILES = frozenset(
    {
        ".github/workflows/platform-production-storage-diagnostics.yml",
        ".github/workflows/platform-production-storage-maintenance.yml",
        ".github/workflows/platform-production-recovery-bootstrap-build.yml",
        ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
    }
)
STORAGE_OPERATIONS_SKILL_FILE = ".agents/skills/platform-storage-retention/SKILL.md"
STORAGE_OPERATIONS_TRIGGER_FILES = frozenset(
    {
        ".github/workflows/platform-production-storage-diagnostics.yml",
        ".github/workflows/platform-production-storage-maintenance.yml",
        STORAGE_OPERATIONS_SKILL_FILE,
    }
)
STORAGE_OPERATIONS_FILES = frozenset(
    {
        *STORAGE_OPERATIONS_WORKFLOW_FILES,
        ".github/workflows/platform-production-autodeploy.yml",
        ".github/workflows/platform-production-recovery-bootstrap-build.yml",
        ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
        STORAGE_OPERATIONS_SKILL_FILE,
        "platform/tools/platform_ci_classifier.py",
        "platform/tools/platform_production_classifier_artifact.py",
        "platform/tests/test_platform_ci_classifier.py",
        "platform/tests/test_platform_release_audit_hardening.py",
        "platform/tests/test_platform_storage_maintenance.py",
        "platform/tests/test_platform_storage_evidence_privacy.py",
        "platform/tools/platform_backup_failure_receipt.py",
        "platform/tools/platform_test_catalog.py",
    }
)
STORAGE_OPERATIONS_REASON = (
    "storage operations change requires full verification and is non-deployable"
)

_DIGEST_FIELDS = (
    "schema",
    "version",
    "target_sha",
    "event",
    "class",
    "expected_gates",
    "runtime_sensitive",
    "deployable",
    "fallback",
    "reason",
    "files",
)


class ClassifierError(ValueError):
    """Raised when a classifier manifest is malformed or inconsistent."""


def _single_line_output(value: object, *, field: str) -> str:
    """Return a bounded GITHUB_OUTPUT-safe value.

    GitHub's line-oriented output protocol treats a newline in a value as a
    second output record.  Classifier reasons originate in repository/event
    metadata, so they must fail closed rather than being copied into a shell
    protocol.  ASCII printable text is sufficient for this small public
    contract and also excludes terminal/control escapes.
    """

    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_OUTPUT_VALUE_LENGTH
        or any(not 0x20 <= ord(character) <= 0x7E for character in value)
    ):
        raise ClassifierError(f"classifier {field} is not a bounded single line")
    return value


def validate_security_workflow_run(
    workflow: Mapping[str, object],
    run: Mapping[str, object],
    statuses: Sequence[Mapping[str, object]],
    *,
    expected_run_id: str,
    expected_run_attempt: str,
    expected_target_sha: str,
) -> None:
    """Validate the exact completed security run that owns a route artifact.

    This is the data contract mirrored by the release workflows' inline
    validators.  Keeping the contract executable here gives the local
    self-tests coverage for every provenance dimension without making a
    production workflow execute source code from the candidate checkout.
    """

    if not isinstance(workflow, Mapping) or not isinstance(run, Mapping):
        raise ClassifierError("security workflow/run payload is malformed")

    # The workflow-dispatch inputs arrive as strings, while GitHub's JSON
    # identifiers are numbers.  Parse the canonical decimal form once, then
    # use the same provenance validator as the production workflow callers.
    try:
        run_id = parse_run_id(expected_run_id, "security run id")
        run_attempt = parse_run_id(expected_run_attempt, "security run attempt")
        validate_security_marker(
            workflow,
            run,
            statuses,
            expected_run_id=run_id,
            expected_attempt=run_attempt,
            expected_target_sha=expected_target_sha,
        )
    except ValueError as exc:
        raise ClassifierError(str(exc)) from exc


def _canonical_payload(manifest: Mapping[str, object]) -> bytes:
    try:
        payload = {field: manifest[field] for field in _DIGEST_FIELDS}
    except KeyError as exc:
        raise ClassifierError(f"manifest is missing digest field: {exc.args[0]}") from exc
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def manifest_digest(manifest: Mapping[str, object]) -> str:
    """Return the digest for the decision-bearing portion of a manifest."""

    return hashlib.sha256(_canonical_payload(manifest)).hexdigest()


def _normalise_files(files: Iterable[str]) -> tuple[list[str], str | None]:
    normalised: list[str] = []
    for value in files:
        if not isinstance(value, str) or not value:
            return [], "malformed changed-file list"
        if "\x00" in value or "\\" in value:
            return [], "malformed changed-file path"
        if value.startswith("/") or value.startswith("../") or "/../" in value:
            return [], "malformed changed-file path"
        if value.startswith("./"):
            value = value[2:]
        if not value or value.endswith("/"):
            return [], "malformed changed-file path"
        normalised.append(value)
    unique = sorted(set(normalised))
    if not unique:
        return [], "changed-file list is empty"
    return unique, None


def _is_out_of_scope(path: str) -> bool:
    return path in OUT_OF_SCOPE_EXACT or path.startswith(OUT_OF_SCOPE_PREFIXES)


def _is_project_guidance_path(path: str) -> bool:
    """Match known guidance file shapes without swallowing unknown paths."""

    if (
        path in PROJECT_GUIDANCE_FILES
        or path in PROJECT_GUIDANCE_RUNTIME_FILES
        or path == "AGENTS.md"
        or path.endswith("/AGENTS.md")
        or path == ".codex/config.toml"
    ):
        return True
    parts = path.split("/")
    if (
        len(parts) == 3
        and parts[:2] == [".codex", "agents"]
        and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*\.toml", parts[2])
    ):
        return True
    if len(parts) == 4 and parts[:2] == [".agents", "skills"]:
        skill_name, filename = parts[2:]
        if (
            re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", skill_name)
            and filename == "SKILL.md"
        ):
            return True
    if len(parts) == 5 and parts[:2] == [".agents", "skills"]:
        skill_name, directory, filename = parts[2:]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", skill_name):
            return False
        if directory == "agents" and filename == "openai.yaml":
            return True
        if directory == "references" and filename.endswith(".md"):
            return True
    return False


def route_files_without_root_guide(files: Sequence[str]) -> list[str]:
    """Ignore only root AGENTS.md when another route path is present."""

    if files.count("AGENTS.md") == 1 and len(files) > 1:
        return [path for path in files if path != "AGENTS.md"]
    return list(files)


def route_files_with_project_guidance_companions(files: Sequence[str]) -> list[str]:
    """Remove only exact project guidance files beside a recognized full route."""

    route_files = route_files_without_root_guide(files)
    established_guidance = PROJECT_GUIDANCE_FILES | PROJECT_GUIDANCE_RUNTIME_FILES
    companions = [path for path in route_files if path in established_guidance]
    if not companions:
        return route_files

    remaining = [path for path in route_files if path not in established_guidance]
    if not remaining:
        return route_files

    route_class, _, _, fallback = _route_for_files(remaining)
    if route_class != "full" or fallback:
        return route_files
    return remaining


def _is_dispatcher_c_pr(paths: set[str]) -> bool:
    return HOST_TOOLS_C_PR_REQUIRED <= paths <= HOST_TOOLS_C_PR_REQUIRED | HOST_TOOLS_C_PR_COMPANIONS


def is_host_tools_c_pr(files: Sequence[str]) -> bool:
    paths = set(files)
    return len(paths) == len(files) and (
        paths == HOST_TOOLS_C_PR_SYSTEMD
        or paths == HOST_TOOLS_C_PR_DEPLOY_SMOKE
        or _is_dispatcher_c_pr(paths)
    )


def _is_host_tools_proof_range(files: Sequence[str]) -> bool:
    """Keep the original proof-plus-dispatcher no-op exclusive to that range."""

    paths = set(files)
    return HOST_TOOLS_C_PR_PROOF <= paths and _is_dispatcher_c_pr(paths - HOST_TOOLS_C_PR_PROOF)


def _is_candidate_packaging_only(files: Sequence[str]) -> bool:
    """Return whether a path set is limited to candidate packaging/CI docs."""

    files = route_files_without_root_guide(files)
    return bool(
        _is_host_tools_provisioning_only(files)
        or _is_host_tools_proof_range(files)
        or _is_orchestrator_control_plane_only(files)
        or (
            any(path in CANDIDATE_PACKAGING_FILES for path in files)
            and all(
                path in CANDIDATE_PACKAGING_FILES or path.startswith(DOCS_PREFIX)
                for path in files
            )
        )
    )


def _is_orchestrator_control_plane_only(files: Sequence[str]) -> bool:
    """Recognize only the closed guidance/tooling family for the orchestrator."""

    files = route_files_without_root_guide(files)
    control_plane = (
        ORCHESTRATOR_CONTROL_PLANE_GUIDANCE_FILES
        | ORCHESTRATOR_CONTROL_PLANE_TOOL_FILES
    )
    has_guidance = any(path in ORCHESTRATOR_CONTROL_PLANE_GUIDANCE_FILES for path in files)
    has_tooling = any(path in ORCHESTRATOR_CONTROL_PLANE_TOOL_FILES for path in files)
    classifier_companion_present = any(
        path in ORCHESTRATOR_CONTROL_PLANE_CLASSIFIER_COMPANION_FILES for path in files
    )
    classifier_companion_complete = (
        classifier_companion_present
        and ORCHESTRATOR_CONTROL_PLANE_CLASSIFIER_COMPANION_FILES.issubset(files)
    )
    standalone_control_plane = bool(
        has_tooling
        and all(
            path in control_plane
            or path.startswith(DOCS_PREFIX)
            or (
                classifier_companion_complete
                and path in ORCHESTRATOR_CONTROL_PLANE_CLASSIFIER_COMPANION_FILES
            )
            for path in files
        )
    )
    paired_candidate_route = bool(
        has_guidance
        and has_tooling
        and all(
            path in control_plane
            or path in CANDIDATE_PACKAGING_FILES
            or path.startswith(DOCS_PREFIX)
            for path in files
        )
    )
    return bool(
        standalone_control_plane or paired_candidate_route
    )


def _is_host_tools_provisioning_only(files: Sequence[str]) -> bool:
    """Recognize C sources, docs, and exact publisher/lock/test companions."""

    files = route_files_without_root_guide(files)
    has_c2_closure_trigger = any(path in HOST_TOOLS_C2_CLOSURE_TRIGGER_FILES for path in files)
    # Runtime-sensitive helpers stay on the deployable route when changed on
    # their own. They are source-only in C only alongside an immutable C
    # recovery/controller entry point that packages and executes that code.
    has_unbundled_live_qa_runtime = any(
        path in LIVE_QA_RUNTIME_C_FILES
        and path not in HOST_TOOLS_RUNTIME_TEST_FILES
        for path in files
    )
    has_unpaired_flat_alembic_runtime = (
        any(path in HOST_TOOLS_FLAT_ALEMBIC_HELPER_FILES for path in files)
        and not HOST_TOOLS_FLAT_ALEMBIC_C_RANGE.issubset(files)
    )
    has_liveqa_runtime_preflight_c_pair = (
        LIVE_QA_RUNTIME_PREFLIGHT_C_RANGE.issubset(files)
    )
    has_provenance_companion = any(
        path in HOST_TOOLS_PROVENANCE_COMPANION_FILES for path in files
    )
    return bool(
        any(path in HOST_TOOLS_PROVISIONING_FILES for path in files)
        and (
            not has_provenance_companion
            or "platform/tools/platform_host_tools_bundle.py" in files
        )
        and (
            not has_unbundled_live_qa_runtime
            or has_liveqa_runtime_preflight_c_pair
            or any(path in C_RUNTIME_ENTRYPOINTS for path in files)
        )
        and not has_unpaired_flat_alembic_runtime
        and all(
            path in HOST_TOOLS_PROVISIONING_FILES
            or path in HOST_TOOLS_C_ROUTE_COMPANION_FILES
            or (has_c2_closure_trigger and path in HOST_TOOLS_C2_TEST_COMPANION_FILES)
            or path in HOST_TOOLS_C_LOCK_COMPANION_FILES
            or path.startswith(DOCS_PREFIX)
            for path in files
        )
    )


def _is_host_tools_c_bootstrap_only(files: Sequence[str]) -> bool:
    """Keep the publisher's recovery route for wholly recovery-only ranges."""

    files = route_files_without_root_guide(files)
    has_c2_closure_trigger = any(path in HOST_TOOLS_C2_CLOSURE_TRIGGER_FILES for path in files)
    has_c2_test_companion = (
        has_c2_closure_trigger
        and any(path in HOST_TOOLS_C2_TEST_COMPANION_FILES for path in files)
    )
    recovery_publisher_only = bool(
        any(path in HOST_TOOLS_C_ROUTE_COMPANION_FILES for path in files)
        and _is_recovery_bootstrap_only(files)
    )
    return bool(
        _is_host_tools_provisioning_only(files)
        and not recovery_publisher_only
        and all(
            path in HOST_TOOLS_PROVISIONING_FILES
            or path in HOST_TOOLS_C_ROUTE_COMPANION_FILES
            or (has_c2_test_companion and path in HOST_TOOLS_C2_TEST_COMPANION_FILES)
            or path in HOST_TOOLS_C_LOCK_COMPANION_FILES
            or path.startswith(DOCS_PREFIX)
            for path in files
        )
    )


def _is_recovery_bootstrap_only(files: Sequence[str]) -> bool:
    """Return whether files are recovery paths plus approved companions/docs."""

    files = route_files_without_root_guide(files)
    return bool(
        any(path in RECOVERY_BOOTSTRAP_FILES for path in files)
        and all(
            path in RECOVERY_BOOTSTRAP_FILES
            or path in RECOVERY_BOOTSTRAP_COMPANION_FILES
            or path.startswith(DOCS_PREFIX)
            for path in files
        )
    )


def _is_storage_operations_only(files: Sequence[str]) -> bool:
    """Return whether files are the exact storage-operations route plus docs."""

    files = route_files_without_root_guide(files)
    return bool(
        any(path in STORAGE_OPERATIONS_TRIGGER_FILES for path in files)
        and all(
            path in STORAGE_OPERATIONS_FILES or path.startswith(DOCS_PREFIX)
            for path in files
        )
    )


def _is_project_guidance_only(files: Sequence[str]) -> bool:
    """Return whether files are from the closed project guidance set plus docs."""

    files = route_files_without_root_guide(files)
    return bool(
        any(_is_project_guidance_path(path) for path in files)
        and not any(path in PROJECT_GUIDANCE_RUNTIME_FILES for path in files)
        and not (
            _is_recovery_bootstrap_only(files)
            or _is_candidate_packaging_only(files)
            or _is_storage_operations_only(files)
        )
        and all(
            _is_project_guidance_path(path) or path.startswith(DOCS_PREFIX)
            for path in files
        )
    )


def _is_project_guidance_runtime_only(files: Sequence[str]) -> bool:
    """Return whether runtime-sensitive project guidance and docs form an exact route."""

    files = route_files_without_root_guide(files)
    return bool(
        any(path in PROJECT_GUIDANCE_RUNTIME_FILES for path in files)
        and all(_is_project_guidance_path(path) or path.startswith(DOCS_PREFIX) for path in files)
        and not (
            _is_recovery_bootstrap_only(files)
            or _is_candidate_packaging_only(files)
            or _is_storage_operations_only(files)
        )
    )


def _is_project_guidance_route(files: Sequence[str]) -> bool:
    return _is_project_guidance_only(files) or _is_project_guidance_runtime_only(files)


def _route_for_files(files: Sequence[str]) -> tuple[str, tuple[str, ...], str, bool]:
    """Return class, gates, reason and whether the path set is a fallback."""

    established_guidance = PROJECT_GUIDANCE_FILES | PROJECT_GUIDANCE_RUNTIME_FILES
    dynamic_guidance_mixed = any(
        _is_project_guidance_path(path) and path not in established_guidance
        for path in files
    ) and not _is_project_guidance_route(files) and not _is_orchestrator_control_plane_only(
        files
    )
    if dynamic_guidance_mixed:
        return (
            "full",
            FULL_GATE_IDS,
            "new project-guidance path mixed with other changes requires fail-closed full verification",
            True,
        )

    if _is_orchestrator_control_plane_only(files):
        return (
            "full",
            FULL_GATE_IDS,
            CANDIDATE_PACKAGING_REASON,
            False,
        )

    if any(
        path.startswith("platform/performance/")
        and path not in PROJECT_GUIDANCE_FILES
        and path != TOURNAMENT_LIFECYCLE_PROFILE_PATH
        for path in files
    ):
        return (
            "full",
            FULL_GATE_IDS,
            "unknown performance evidence path requires fail-closed full verification",
            True,
        )
    if _is_recovery_bootstrap_only(files):
        return (
            "full",
            FULL_GATE_IDS,
            RECOVERY_BOOTSTRAP_REASON,
            False,
        )
    if all(path.startswith(DOCS_PREFIX) for path in files):
        return (
            "docs-only",
            DOCS_ONLY_GATE_IDS,
            DOCS_ONLY_REASON,
            False,
        )
    if _is_project_guidance_only(files):
        return (
            "full",
            FULL_GATE_IDS,
            PROJECT_GUIDANCE_REASON,
            False,
        )
    if _is_project_guidance_runtime_only(files):
        return (
            "full",
            FULL_GATE_IDS,
            PROJECT_GUIDANCE_RUNTIME_REASON,
            False,
        )
    if all(_is_out_of_scope(path) for path in files):
        return (
            "out-of-scope",
            OUT_OF_SCOPE_GATE_IDS,
            "change is outside the active platform application",
            False,
        )
    if all(
        path.startswith(FULL_PREFIXES) or path == STORAGE_OPERATIONS_SKILL_FILE
        for path in files
    ):
        return (
        "full",
        FULL_GATE_IDS,
        "platform or workflow change requires the full deterministic suite",
        False,
    )
    return (
        "full",
        FULL_GATE_IDS,
        "unknown or global path requires fail-closed full verification",
        True,
    )


def _build_manifest(
    *,
    target_sha: str,
    event: str,
    files: Sequence[str],
    branch: str,
    fallback: bool,
    reason: str,
    route_class: str,
    expected_gates: Sequence[str],
    runtime_sensitive: bool = False,
    non_deployable: bool = False,
) -> dict[str, object]:
    reason = _single_line_output(reason, field="reason")
    deployable = (
        route_class == "full"
        and not fallback
        and not non_deployable
        and event == "push"
        and branch == "dev"
        and bool(SHA_RE.fullmatch(target_sha))
    )
    payload: dict[str, object] = {
        "schema": MANIFEST_SCHEMA,
        "version": MANIFEST_VERSION,
        "target_sha": target_sha,
        "event": event,
        "class": route_class,
        "expected_gates": list(expected_gates),
        "runtime_sensitive": runtime_sensitive,
        "deployable": deployable,
        "fallback": fallback,
        "reason": reason,
        "files": list(files),
    }
    payload["digest"] = manifest_digest(payload)
    return payload


def classify(
    files: Iterable[str],
    *,
    event: str,
    target_sha: str,
    branch: str = "",
    repository_ready: bool = True,
    fallback_reason: str | None = None,
    same_repository_dev_pr: bool = False,
) -> dict[str, object]:
    """Build a validated route manifest from a changed-file list.

    ``repository_ready=False`` models shallow/unavailable git state.  It is
    intentionally separate from file classification so tests can prove that
    a seemingly docs-only list still fails closed when provenance is weak.
    """

    raw_files = list(files)
    normalised, malformed_reason = _normalise_files(raw_files)
    runtime_sensitive = any(path in RUNTIME_SENSITIVE_FILES for path in normalised)
    target_sha = target_sha.lower() if isinstance(target_sha, str) else ""
    event = event if isinstance(event, str) else ""
    branch = branch if isinstance(branch, str) else ""
    # Only a complete pull-request/push range can prove that a non-sensitive
    # route is safe.  Dispatch/merge-group events and every unavailable or
    # malformed range therefore expose the conservative value for later
    # workflow consumption, even when a caller supplied a plausible file list.
    runtime_sensitive = (
        event not in {"pull_request", "push"}
        or not repository_ready
        or malformed_reason is not None
        or not normalised
        or SHA_RE.fullmatch(target_sha) is None
        or any(path in RUNTIME_SENSITIVE_FILES for path in normalised)
    )

    if not repository_ready:
        return _build_manifest(
            target_sha=target_sha,
            event=event,
            files=normalised,
            branch=branch,
            fallback=True,
            reason=fallback_reason or "repository state is shallow or unavailable",
            route_class="full",
            expected_gates=FULL_GATE_IDS,
            runtime_sensitive=runtime_sensitive,
        )
    if event not in KNOWN_EVENTS:
        return _build_manifest(
            target_sha=target_sha,
            event=event or "unknown",
            files=normalised,
            branch=branch,
            fallback=True,
            reason="event is missing or unknown",
            route_class="full",
            expected_gates=FULL_GATE_IDS,
            runtime_sensitive=runtime_sensitive,
        )
    if event == "merge_group":
        return _build_manifest(
            target_sha=target_sha,
            event=event,
            files=normalised,
            branch=branch,
            fallback=True,
            reason="merge_group requires full CI and has no deployment authority",
            route_class="full",
            expected_gates=FULL_GATE_IDS,
            runtime_sensitive=runtime_sensitive,
        )
    if malformed_reason:
        return _build_manifest(
            target_sha=target_sha,
            event=event,
            files=[],
            branch=branch,
            fallback=True,
            reason=malformed_reason,
            route_class="full",
            expected_gates=FULL_GATE_IDS,
            runtime_sensitive=runtime_sensitive,
        )
    if not SHA_RE.fullmatch(target_sha):
        return _build_manifest(
            target_sha=target_sha,
            event=event,
            files=normalised,
            branch=branch,
            fallback=True,
            reason="target SHA is missing or malformed",
            route_class="full",
            expected_gates=FULL_GATE_IDS,
            runtime_sensitive=runtime_sensitive,
        )
    if not normalised:
        return _build_manifest(
            target_sha=target_sha,
            event=event,
            files=[],
            branch=branch,
            fallback=True,
            reason="changed-file list is missing",
            route_class="full",
            expected_gates=FULL_GATE_IDS,
            runtime_sensitive=runtime_sensitive,
        )

    # Exact project-owned guidance files are ignored only beside another known
    # full route. Guidance-only plus platform docs has its own non-deployable
    # route; any unknown path remains on the fail-closed fallback.
    project_guidance_only = _is_project_guidance_only(normalised)
    project_guidance_runtime_only = _is_project_guidance_runtime_only(normalised)
    if project_guidance_only or project_guidance_runtime_only:
        route_files = normalised
        route_class = "full"
        expected_gates = FULL_GATE_IDS
        reason = (
            PROJECT_GUIDANCE_RUNTIME_REASON
            if project_guidance_runtime_only
            else PROJECT_GUIDANCE_REASON
        )
        fallback = False
    else:
        route_files = route_files_with_project_guidance_companions(normalised)
        route_class, expected_gates, reason, fallback = _route_for_files(route_files)
    runtime_sensitive = runtime_sensitive or fallback
    host_tools_provisioning_only = _is_host_tools_provisioning_only(route_files)
    host_tools_c_bootstrap_only = _is_host_tools_c_bootstrap_only(normalised)
    if not fallback and (
        host_tools_provisioning_only
        or (event == "push" and _is_host_tools_proof_range(normalised))
    ):
        # C changes the pinned host controller but does not activate app bytes.
        # Keep its route full-CI and non-deployable while allowing the next P
        # source to pin it without AUTO opening an app deployment.
        runtime_sensitive = False
    candidate_packaging_only = _is_candidate_packaging_only(route_files)
    recovery_bootstrap_only = _is_recovery_bootstrap_only(route_files)
    storage_operations_only = _is_storage_operations_only(route_files)
    project_guidance_only = _is_project_guidance_only(route_files)
    project_guidance_runtime_only = _is_project_guidance_runtime_only(route_files)
    if storage_operations_only:
        route_class = "full"
        expected_gates = FULL_GATE_IDS
        fallback = False
    if host_tools_c_bootstrap_only:
        # A C source package may overlap the recovery-bootstrap file family.
        # Select the non-activating C bootstrap route for that exact closed
        # host-tools set so the immutable C2 pin is validated independently of
        # the candidate C closure. Ordinary recovery-bootstrap ranges retain
        # their existing route and strict resolver behavior.
        reason = CANDIDATE_PACKAGING_REASON
    elif recovery_bootstrap_only:
        reason = RECOVERY_BOOTSTRAP_REASON
    elif candidate_packaging_only:
        reason = CANDIDATE_PACKAGING_REASON
    elif storage_operations_only:
        reason = STORAGE_OPERATIONS_REASON
    elif project_guidance_only:
        reason = PROJECT_GUIDANCE_REASON
    elif project_guidance_runtime_only:
        reason = PROJECT_GUIDANCE_RUNTIME_REASON
    if (
        event == "pull_request"
        and same_repository_dev_pr
        and not runtime_sensitive
        and not fallback
        and not candidate_packaging_only
        and not recovery_bootstrap_only
        and not storage_operations_only
        and not project_guidance_only
        and normalised
        and all(path.startswith(WEB_PR_PREFIX) for path in normalised)
    ):
        route_class = "web-pr-only"
        expected_gates = WEB_PR_GATE_IDS
        reason = WEB_PR_REASON
    return _build_manifest(
        target_sha=target_sha,
        event=event,
        files=normalised,
        branch=branch,
        fallback=fallback,
        reason=reason,
        route_class=route_class,
        expected_gates=expected_gates,
        runtime_sensitive=runtime_sensitive or storage_operations_only,
        non_deployable=(
            candidate_packaging_only
            or recovery_bootstrap_only
            or storage_operations_only
            or project_guidance_only
            or project_guidance_runtime_only
        ),
    )


def classify_cumulative_baseline_paths(
    files: Sequence[str], *, target_sha: str
) -> dict[str, object]:
    """Classify a complete X-to-target path set for baseline reconciliation.

    Root ``AGENTS.md`` is handled by :func:`classify` as a non-artifact
    companion only when the remaining paths already form a recognized route.
    The returned manifest retains the complete path set, including the guide,
    so its digest and provenance still bind every changed path. Recovery,
    candidate-packaging and storage no-op routes keep their existing
    non-deployable classification; unknown paths remain fail-closed.
    """

    return classify(
        files,
        event="push",
        branch="dev",
        target_sha=target_sha,
        repository_ready=True,
    )


def validate_manifest(
    manifest: Mapping[str, object],
    *,
    expected_target_sha: str | None = None,
    require_deployable: bool = False,
) -> None:
    """Validate a classifier artifact and optional exact-release authority."""

    if not isinstance(manifest, Mapping):
        raise ClassifierError("classifier manifest must be a JSON object")
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise ClassifierError("unsupported classifier manifest schema")
    if manifest.get("version") != MANIFEST_VERSION:
        raise ClassifierError("unsupported classifier manifest version")
    route_class = manifest.get("class")
    expected_by_class = {
        "docs-only": DOCS_ONLY_GATE_IDS,
        "out-of-scope": OUT_OF_SCOPE_GATE_IDS,
        "full": FULL_GATE_IDS,
        "web-pr-only": WEB_PR_GATE_IDS,
    }
    if route_class not in expected_by_class:
        raise ClassifierError("classifier manifest class is invalid")
    if tuple(manifest.get("expected_gates", ())) != expected_by_class[route_class]:
        raise ClassifierError("classifier expected gates do not match its class")
    runtime_sensitive = manifest.get("runtime_sensitive")
    if not isinstance(runtime_sensitive, bool):
        raise ClassifierError("classifier runtime_sensitive must be boolean")
    target_sha = manifest.get("target_sha")
    if not isinstance(target_sha, str):
        raise ClassifierError("classifier target_sha must be a string")
    event = manifest.get("event")
    if not isinstance(event, str) or not event:
        raise ClassifierError("classifier event is missing")
    for field in ("deployable", "fallback"):
        if not isinstance(manifest.get(field), bool):
            raise ClassifierError(f"classifier {field} must be boolean")
    if not manifest["fallback"] and (
        not target_sha or not SHA_RE.fullmatch(target_sha)
    ):
        raise ClassifierError("classifier target_sha is malformed")
    if not isinstance(manifest.get("reason"), str) or not manifest["reason"]:
        raise ClassifierError("classifier reason is missing")
    _single_line_output(manifest["reason"], field="reason")
    files = manifest.get("files")
    if not isinstance(files, list) or any(not isinstance(path, str) for path in files):
        raise ClassifierError("classifier files must be a list of strings")
    if route_class == "web-pr-only" and (
        event != "pull_request"
        or manifest["fallback"]
        or manifest["deployable"]
        or runtime_sensitive
        or not files
        or any(not path.startswith(WEB_PR_PREFIX) for path in files)
    ):
        raise ClassifierError("web-only PR route does not match its exact file family")
    recovery_bootstrap_only = _is_recovery_bootstrap_only(files)
    storage_operations_only = _is_storage_operations_only(files)
    project_guidance_only = _is_project_guidance_only(files)
    project_guidance_runtime_only = _is_project_guidance_runtime_only(files)
    expected_runtime_sensitive = (
        manifest["fallback"]
        or event not in {"pull_request", "push"}
        or (
            any(path in RUNTIME_SENSITIVE_FILES for path in files)
            and not _is_host_tools_provisioning_only(files)
            and not (event == "push" and _is_host_tools_proof_range(files))
        )
        or storage_operations_only
    )
    if runtime_sensitive != expected_runtime_sensitive:
        raise ClassifierError("classifier runtime_sensitive does not match its route")
    digest = manifest.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ClassifierError("classifier digest is malformed")
    if digest != manifest_digest(manifest):
        raise ClassifierError("classifier digest does not match the manifest")
    if manifest["fallback"] and manifest["deployable"]:
        raise ClassifierError("fallback classifier route cannot be deployable")
    if route_class != "full" and manifest["deployable"]:
        raise ClassifierError("only the full route can be deployable")
    if (
        route_class == "full"
        and not manifest["fallback"]
        and (
            _is_candidate_packaging_only(files)
            or recovery_bootstrap_only
            or storage_operations_only
            or project_guidance_only
            or project_guidance_runtime_only
        )
        and manifest["deployable"]
    ):
        raise ClassifierError("review-only packaging route cannot be deployable")
    if storage_operations_only and manifest.get("reason") != STORAGE_OPERATIONS_REASON:
        raise ClassifierError("storage-operations route reason is inconsistent")
    if manifest.get("reason") == STORAGE_OPERATIONS_REASON and not storage_operations_only:
        raise ClassifierError("storage-operations route does not match its exact file family")
    if project_guidance_only and (
        manifest.get("reason") != PROJECT_GUIDANCE_REASON
        or manifest["deployable"]
        or manifest["fallback"]
    ):
        raise ClassifierError("project-guidance route fields are inconsistent")
    if manifest.get("reason") == PROJECT_GUIDANCE_REASON and not project_guidance_only:
        raise ClassifierError("project-guidance route does not match its exact file family")
    if project_guidance_runtime_only and (
        manifest.get("reason") != PROJECT_GUIDANCE_RUNTIME_REASON
        or manifest["deployable"]
        or manifest["fallback"]
        or not runtime_sensitive
    ):
        raise ClassifierError("runtime-sensitive project-guidance route fields are inconsistent")
    if manifest.get("reason") == PROJECT_GUIDANCE_RUNTIME_REASON and not project_guidance_runtime_only:
        raise ClassifierError("runtime-sensitive project-guidance route does not match its exact file family")
    if expected_target_sha is not None and target_sha != expected_target_sha:
        raise ClassifierError("classifier target_sha does not match the release SHA")
    if require_deployable:
        if (
            route_class != "full"
            or event != "push"
            or manifest["fallback"]
            or not manifest["deployable"]
        ):
            raise ClassifierError("classifier route is not deployable")


def _git_changed_files(
    *,
    repo_root: Path,
    event: str,
    event_payload: Mapping[str, object],
) -> tuple[list[str], bool, str | None]:
    """Read changed files from complete git history, without shell parsing."""

    try:
        shallow = subprocess.run(
            ["git", "rev-parse", "--is-shallow-repository"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return [], False, "git repository state is unavailable"
    if shallow == "true":
        return [], False, "git checkout is shallow"

    if event == "pull_request":
        pull_request = event_payload.get("pull_request")
        if not isinstance(pull_request, Mapping):
            return [], False, "pull request metadata is missing"
        base = (pull_request.get("base") or {})
        head = (pull_request.get("head") or {})
        base_sha = base.get("sha") if isinstance(base, Mapping) else None
        head_sha = head.get("sha") if isinstance(head, Mapping) else None
    elif event == "push":
        base_sha = event_payload.get("before")
        head_sha = event_payload.get("after")
        if not head_sha:
            head_sha = event_payload.get("head_commit", {})
            head_sha = head_sha.get("id") if isinstance(head_sha, Mapping) else None
    else:
        return [], False, "event does not provide a safe changed-file range"

    if (
        not isinstance(base_sha, str)
        or not isinstance(head_sha, str)
        or not SHA_RE.fullmatch(base_sha)
        or not SHA_RE.fullmatch(head_sha)
        or set(base_sha) == {"0"}
    ):
        return [], False, "changed-file range is missing or malformed"
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "-z", base_sha, head_sha, "--"],
            cwd=repo_root,
            check=True,
            capture_output=True,
        )
        decoded = result.stdout.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError, subprocess.CalledProcessError):
        return [], False, "changed-file range cannot be resolved"
    return decoded.rstrip("\x00").split("\x00") if decoded else [], True, None


def _load_event_payload(path: Path) -> Mapping[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ClassifierError(f"GitHub event payload is unreadable: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ClassifierError("GitHub event payload must be an object")
    return payload


def _is_same_repository_dev_pr(
    event_payload: Mapping[str, object], repository: str
) -> bool:
    pull_request = event_payload.get("pull_request")
    if not isinstance(pull_request, Mapping) or not repository:
        return False
    base = pull_request.get("base")
    head = pull_request.get("head")
    if not isinstance(base, Mapping) or not isinstance(head, Mapping):
        return False
    base_repo = base.get("repo")
    head_repo = head.get("repo")
    return bool(
        base.get("ref") == "dev"
        and isinstance(base_repo, Mapping)
        and isinstance(head_repo, Mapping)
        and base_repo.get("full_name") == repository
        and head_repo.get("full_name") == repository
    )


def _write_github_output(path: Path, manifest: Mapping[str, object]) -> None:
    manifest_files = manifest.get("files")
    host_tools_c_bootstrap_only = bool(
        manifest.get("class") == "full"
        and manifest.get("reason") == CANDIDATE_PACKAGING_REASON
        and manifest.get("deployable") is False
        and manifest.get("fallback") is False
        and manifest.get("runtime_sensitive") is False
        and isinstance(manifest_files, list)
        and all(isinstance(item, str) for item in manifest_files)
        and _is_host_tools_c_bootstrap_only(manifest_files)
    )
    values = {
        "class": manifest["class"],
        "event": manifest["event"],
        "deployable": str(manifest["deployable"]).lower(),
        "fallback": str(manifest["fallback"]).lower(),
        "host_tools_c_bootstrap_only": str(host_tools_c_bootstrap_only).lower(),
        "host_tools_c_pr_only": str(
            host_tools_c_bootstrap_only
            and manifest.get("event") == "pull_request"
            and is_host_tools_c_pr(manifest_files)
        ).lower(),
        "expected_gates": json.dumps(manifest["expected_gates"], separators=(",", ":")),
        "target_sha": manifest["target_sha"],
        "digest": manifest["digest"],
        "reason": manifest["reason"],
        "runtime_sensitive": str(manifest["runtime_sensitive"]).lower(),
    }
    with path.open("a", encoding="utf-8") as output:
        for key, value in values.items():
            if isinstance(value, (dict, list, tuple)):
                encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
            else:
                encoded = str(value)
            output.write(f"{key}={_single_line_output(encoded, field=key)}\n")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--target-sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--branch", default=os.environ.get("GITHUB_REF_NAME", ""))
    parser.add_argument("--event-file", type=Path)
    parser.add_argument("--files-file", type=Path)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--github-output", type=Path)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    event_payload: Mapping[str, object] = {}
    same_repository_dev_pr = False
    if args.event_file is not None:
        try:
            event_payload = _load_event_payload(args.event_file)
        except ClassifierError as exc:
            manifest = classify(
                [],
                event=args.event,
                target_sha=args.target_sha,
                branch=args.branch,
                repository_ready=False,
                fallback_reason=str(exc),
            )
        else:
            same_repository_dev_pr = _is_same_repository_dev_pr(
                event_payload, os.environ.get("GITHUB_REPOSITORY", "")
            )
            event = args.event
            if args.files_file is not None:
                try:
                    files = args.files_file.read_text(encoding="utf-8").splitlines()
                except (OSError, UnicodeError) as exc:
                    manifest = classify(
                        [],
                        event=event,
                        target_sha=args.target_sha,
                        branch=args.branch,
                        repository_ready=False,
                        fallback_reason=f"changed-file list is unreadable: {exc}",
                    )
                else:
                    manifest = classify(
                        files,
                        event=event,
                        target_sha=args.target_sha,
                        branch=args.branch,
                        same_repository_dev_pr=same_repository_dev_pr,
                    )
            else:
                files, ready, reason = _git_changed_files(
                    repo_root=args.repo_root,
                    event=event,
                    event_payload=event_payload,
                )
                manifest = classify(
                    files,
                    event=event,
                    target_sha=args.target_sha,
                    branch=args.branch,
                    repository_ready=ready,
                    fallback_reason=reason,
                    same_repository_dev_pr=same_repository_dev_pr,
                )
    elif args.files_file is not None:
        try:
            files = args.files_file.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            manifest = classify(
                [],
                event=args.event,
                target_sha=args.target_sha,
                branch=args.branch,
                repository_ready=False,
                fallback_reason=f"changed-file list is unreadable: {exc}",
            )
        else:
            manifest = classify(
                files,
                event=args.event,
                target_sha=args.target_sha,
                branch=args.branch,
            )
    else:
        try:
            event_payload = _load_event_payload(
                args.event_file or Path(os.environ.get("GITHUB_EVENT_PATH", ""))
            )
        except ClassifierError as exc:
            manifest = classify(
                [],
                event=args.event,
                target_sha=args.target_sha,
                branch=args.branch,
                repository_ready=False,
                fallback_reason=str(exc),
            )
        else:
            same_repository_dev_pr = _is_same_repository_dev_pr(
                event_payload, os.environ.get("GITHUB_REPOSITORY", "")
            )
            files, ready, reason = _git_changed_files(
                repo_root=args.repo_root,
                event=args.event,
                event_payload=event_payload,
            )
            manifest = classify(
                files,
                event=args.event,
                target_sha=args.target_sha,
                branch=args.branch,
                repository_ready=ready,
                fallback_reason=reason,
                same_repository_dev_pr=same_repository_dev_pr,
            )

    validate_manifest(manifest)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if args.github_output is not None:
        args.github_output.parent.mkdir(parents=True, exist_ok=True)
        _write_github_output(args.github_output, manifest)
    print(json.dumps(manifest, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ClassifierError as exc:
        print(f"classifier error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
