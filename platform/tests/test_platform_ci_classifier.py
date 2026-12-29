from __future__ import annotations

import ast
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
import warnings
import zipfile

import yaml

from tools.platform_ci_classifier import (
    CANDIDATE_PACKAGING_FILES,
    CANDIDATE_PACKAGING_REASON,
    HOST_TOOLS_C_ROUTE_COMPANION_FILES,
    HOST_TOOLS_C_PR_COMPANIONS,
    HOST_TOOLS_C_PR_DEPLOY_SMOKE,
    HOST_TOOLS_C_PR_PROOF,
    HOST_TOOLS_C_PR_REQUIRED,
    HOST_TOOLS_C_PR_SYSTEMD,
    HOST_TOOLS_C2_CLOSURE_TRIGGER_FILES,
    HOST_TOOLS_C2_TEST_COMPANION_FILES,
    HOST_TOOLS_C_LOCK_COMPANION_FILES,
    HOST_TOOLS_C_LOCK_COMPANION_PATH,
    HOST_TOOLS_PROVISIONING_FILES,
    HOST_TOOLS_RUNTIME_TEST_FILES,
    LIVE_QA_RUNTIME_PREFLIGHT_C_RANGE,
    DOCS_ONLY_GATE_IDS,
    DOCS_ONLY_REASON,
    FULL_GATE_IDS,
    OUT_OF_SCOPE_GATE_IDS,
    PROJECT_GUIDANCE_FILES,
    PROJECT_GUIDANCE_REASON,
    PROJECT_GUIDANCE_RUNTIME_REASON,
    RECOVERY_BOOTSTRAP_FILES,
    RECOVERY_BOOTSTRAP_COMPANION_FILES,
    RECOVERY_BOOTSTRAP_REASON,
    RUNTIME_SENSITIVE_FILES,
    STORAGE_OPERATIONS_FILES,
    STORAGE_OPERATIONS_REASON,
    STORAGE_OPERATIONS_TRIGGER_FILES,
    WEB_PR_GATE_IDS,
    _is_host_tools_provisioning_only,
    _is_host_tools_c_bootstrap_only,
    is_host_tools_c_pr,
    _is_recovery_bootstrap_only,
    ClassifierError,
    SECURITY_WORKFLOW_NAME,
    SECURITY_WORKFLOW_PATH,
    classify,
    classify_cumulative_baseline_paths,
    _is_same_repository_dev_pr,
    manifest_digest,
    validate_security_workflow_run,
    validate_manifest,
)
from tools.platform_ci_classifier import _write_github_output
from tools.platform_safe_zip import UnsafeZipError, extract_single_manifest
from tools.platform_verify_contract import host_tools_pin_verification_issues
from tools.platform_production_classifier_artifact import (
    ClassifierArtifactError,
    validate_metadata as validate_production_classifier_metadata,
    validate_manifest as validate_production_classifier_manifest,
)
from tools.platform_workflow_provenance import ProvenanceError, validate_security_marker
from tools.platform_deploy_baseline import (
    classify_cumulative_baseline,
    validate_cumulative_reconcile_route,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
SECURITY_WORKFLOW = REPO_ROOT / ".github/workflows/platform-security.yml"
AUTO_DEPLOY_WORKFLOW = REPO_ROOT / ".github/workflows/platform-production-autodeploy.yml"
PRODUCTION_WORKFLOW = REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
STATUS_FINALIZER_WORKFLOW = REPO_ROOT / ".github/workflows/platform-security-status-finalizer.yml"
RECOVERY_BUILD_WORKFLOW = REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-build.yml"
RECOVERY_PUBLISH_WORKFLOW = REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-publish.yml"


def _workflow_python_blocks(path: Path, step_name: str) -> list[str]:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    matching = [
        step
        for job in workflow.get("jobs", {}).values()
        for step in job.get("steps", [])
        if step.get("name") == step_name
    ]
    if len(matching) != 1 or not isinstance(matching[0].get("run"), str):
        raise AssertionError(f"expected one runnable workflow step: {step_name}")
    blocks = re.findall(r"<<'PY'\n(.*?)\n\s*PY(?:\n|$)", matching[0]["run"], re.DOTALL)
    return [textwrap.dedent(block) for block in blocks]


def _python_set_assignment(source: str, name: str) -> set[str]:
    tree = ast.parse(source)
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name
            for target in statement.targets
        ):
            value = ast.literal_eval(statement.value)
            if isinstance(value, set) and all(isinstance(item, str) for item in value):
                return value
    raise AssertionError(f"missing exact set assignment: {name}")

# PR117's exact changed-path set is retained in a bounded graph fixture. The
# push range is first parent -> merge; the PR range is base -> source head.
PR117_CHANGED_FILES = frozenset(
    {
        ".github/workflows/platform-host-tools-candidate.yml",
        ".github/workflows/platform-production-autodeploy.yml",
        ".github/workflows/platform-security.yml",
        "platform/docs/CURRENT.md",
        "platform/docs/adr/production-host-tools-provisioning.md",
        "platform/docs/deployment-runbook.md",
        "platform/docs/development-guide.md",
        "platform/docs/test-suite-governance.md",
        "platform/tests/test_platform_ci_classifier.py",
        "platform/tests/test_platform_host_tools_bundle.py",
        "platform/tools/platform_ci_classifier.py",
        "platform/tools/platform_host_tools_candidate.py",
        "platform/tools/platform_test_catalog.py",
        "platform/tools/platform_verify_contract.py",
    }
)


class PlatformCiClassifierTests(unittest.TestCase):
    TARGET_SHA = "a" * 40

    def _run_classifier_fixture(
        self,
        *,
        event: str,
        payload: dict[str, object],
        target_sha: str,
        branch: str,
        repo_root: Path | None = None,
    ) -> dict[str, object]:
        """Generate one artifact through the production classifier CLI."""

        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root = Path(temporary)
            event_path = root / "event.json"
            output_path = root / "classifier-manifest.json"
            event_path.write_text(json.dumps(payload), encoding="utf-8")
            completed = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "platform/tools/platform_ci_classifier.py"),
                    "--event",
                    event,
                    "--target-sha",
                    target_sha,
                    "--branch",
                    branch,
                    "--event-file",
                    str(event_path),
                    "--repo-root",
                    str(repo_root or REPO_ROOT),
                    "--output",
                    str(output_path),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return json.loads(output_path.read_text(encoding="utf-8"))

    def _run_auto_deploy_manifest_contract(
        self, manifest: dict[str, object], *, expect_success: bool = True
    ) -> dict[str, str]:
        """Pass a generated manifest through auto-deploy's shared validator and projection."""

        workflow = AUTO_DEPLOY_WORKFLOW.read_text(encoding="utf-8")
        marker = (
            '          /usr/bin/python3 - "$manifest_b64" "$GITHUB_OUTPUT" <<\'PY\'\n'
        )
        start = workflow.index(marker) + len(marker)
        end = workflow.index("          PY\n", start)
        contract = textwrap.dedent(workflow[start:end])
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root = Path(temporary)
            archive_path = self._write_production_classifier_archive(root, manifest)
            output_path = root / "github-output"
            validated = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"),
                    "manifest",
                    str(archive_path),
                    "--target-sha",
                    str(manifest["target_sha"]),
                    "--allow-docs-only",
                    "--allow-candidate-packaging",
                    "--allow-out-of-scope",
                    "--allow-project-guidance",
                    "--emit-manifest-base64",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if expect_success:
                self.assertEqual(validated.returncode, 0, validated.stderr)
            else:
                self.assertNotEqual(validated.returncode, 0)
                return {}
            completed = subprocess.run(
                [sys.executable, "-", validated.stdout.strip(), str(output_path)],
                input=contract,
                cwd=REPO_ROOT,
                check=False,
                capture_output=True,
                text=True,
            )
            if expect_success:
                self.assertEqual(completed.returncode, 0, completed.stderr)
            else:
                self.assertNotEqual(completed.returncode, 0)
                return {}
            output: dict[str, str] = {}
            for line in output_path.read_text(encoding="utf-8").splitlines():
                key, value = line.split("=", 1)
                output[key] = value
            return output

    def _write_production_classifier_archive(
        self, root: Path, manifest: dict[str, object]
    ) -> Path:
        archive_path = root / "classifier.zip"
        member = zipfile.ZipInfo("classifier-manifest.json")
        member.create_system = 3
        member.external_attr = (stat.S_IFREG | 0o600) << 16
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                member,
                json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            )
        return archive_path

    def test_docs_only_route_is_nondeployable_and_digest_bound(self) -> None:
        manifest = classify(
            ["platform/docs/CURRENT.md", "platform/docs/test-suite-governance.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(manifest["schema"], 1)
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(manifest["class"], "docs-only")
        self.assertEqual(manifest["expected_gates"], list(DOCS_ONLY_GATE_IDS))
        self.assertFalse(manifest["deployable"])
        self.assertFalse(manifest["fallback"])
        validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)
        self.assertEqual(manifest["digest"], manifest_digest(manifest))

    def test_project_guidance_route_is_closed_full_verified_and_nondeployable(self) -> None:
        files = sorted(
            {*PROJECT_GUIDANCE_FILES, "platform/docs/test-suite-governance.md"}
        )
        manifest = classify(
            files,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(manifest["class"], "full")
        self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(manifest["reason"], PROJECT_GUIDANCE_REASON)
        self.assertFalse(manifest["runtime_sensitive"])
        self.assertFalse(manifest["deployable"])
        self.assertFalse(manifest["fallback"])
        validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)

        new_guidance = classify(
            [".agents/skills/new-role/SKILL.md", ".codex/config.toml", "platform/docs/test-suite-governance.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(new_guidance["fallback"])
        self.assertFalse(new_guidance["deployable"])
        self.assertEqual(new_guidance["reason"], PROJECT_GUIDANCE_REASON)
        validate_manifest(new_guidance, expected_target_sha=self.TARGET_SHA)

        new_role_only = classify(
            [".codex/agents/another-reviewer.toml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(new_role_only["fallback"])
        self.assertFalse(new_role_only["deployable"])
        self.assertEqual(new_role_only["reason"], PROJECT_GUIDANCE_REASON)
        validate_manifest(new_role_only, expected_target_sha=self.TARGET_SHA)

        nested_agent_guide = classify(
            ["platform/apps/new_area/AGENTS.md", "platform/docs/test-suite-governance.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(nested_agent_guide["fallback"])
        self.assertFalse(nested_agent_guide["deployable"])
        self.assertEqual(nested_agent_guide["reason"], PROJECT_GUIDANCE_REASON)
        validate_manifest(nested_agent_guide, expected_target_sha=self.TARGET_SHA)

        mixed_runtime = classify(
            [".agents/skills/new-role/SKILL.md", "platform/tools/platform_build_release.sh"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(mixed_runtime["runtime_sensitive"])
        self.assertTrue(mixed_runtime["fallback"])
        self.assertFalse(mixed_runtime["deployable"])
        self.assertEqual(mixed_runtime["class"], "full")
        validate_manifest(mixed_runtime, expected_target_sha=self.TARGET_SHA)

        standalone_orchestrator = classify(
            [
                "platform/tools/platform_orchestrator_branches.py",
                "platform/tests/test_platform_orchestrator_branches.py",
                "platform/docs/agent-orchestration.md",
                "platform/docs/test-suite-governance.md",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(standalone_orchestrator["class"], "full")
        self.assertEqual(standalone_orchestrator["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(standalone_orchestrator["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(standalone_orchestrator["fallback"])
        self.assertFalse(standalone_orchestrator["runtime_sensitive"])
        self.assertFalse(standalone_orchestrator["deployable"])
        validate_manifest(standalone_orchestrator, expected_target_sha=self.TARGET_SHA)

        current_six_path_package = classify(
            [
                "platform/tools/platform_orchestrator_branches.py",
                "platform/tests/test_platform_orchestrator_branches.py",
                "platform/docs/agent-orchestration.md",
                "platform/docs/test-suite-governance.md",
                "platform/tools/platform_ci_classifier.py",
                "platform/tests/test_platform_ci_classifier.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(current_six_path_package["class"], "full")
        self.assertEqual(current_six_path_package["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(current_six_path_package["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(current_six_path_package["fallback"])
        self.assertFalse(current_six_path_package["runtime_sensitive"])
        self.assertFalse(current_six_path_package["deployable"])
        validate_manifest(current_six_path_package, expected_target_sha=self.TARGET_SHA)

        cumulative_orchestrator_paths = [
            ".codex/agents/executor.toml",
            ".codex/agents/frontend-reviewer.toml",
            ".codex/agents/orchestrator.toml",
            ".codex/agents/platform-explorer.toml",
            ".codex/agents/platform-qa-reviewer.toml",
            ".codex/agents/release-safety-reviewer.toml",
            ".codex/config.toml",
            ".codex/orchestrator-policy.toml",
            ".github/workflows/platform-codex-archive-retention-build.yml",
            ".github/workflows/platform-security.yml",
            "AGENTS.md",
            "platform/docs/README.md",
            "platform/docs/agent-orchestration.md",
            "platform/docs/agent-routing.json",
            "platform/docs/agent-token-efficiency.md",
            "platform/docs/codex-archive-retention.md",
            "platform/docs/development-guide.md",
            "platform/docs/documentation-governance.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_codex_archive_retention.py",
            "platform/tests/test_platform_orchestrator.py",
            "platform/tests/test_platform_orchestrator_branches.py",
            "platform/tests/test_platform_orchestrator_metrics.py",
            "platform/tests/test_platform_orchestrator_policy.py",
            "platform/tests/test_platform_orchestrator_state.py",
            "platform/tests/test_platform_orchestrator_tasks.py",
            "platform/tests/test_platform_verification_contract.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_docs_check.py",
            "platform/tools/platform_orchestrator.py",
            "platform/tools/platform_orchestrator_branches.py",
            "platform/tools/platform_orchestrator_metrics.py",
            "platform/tools/platform_orchestrator_policy.py",
            "platform/tools/platform_orchestrator_state.py",
            "platform/tools/platform_orchestrator_tasks.py",
            "platform/tools/platform_test_catalog.py",
            "platform/tools/platform_verify.py",
            "platform/tools/platform_verify_contract.py",
        ]
        cumulative_orchestrator = classify_cumulative_baseline_paths(
            cumulative_orchestrator_paths,
            target_sha=self.TARGET_SHA,
        )
        self.assertEqual(cumulative_orchestrator["class"], "full")
        self.assertEqual(cumulative_orchestrator["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(cumulative_orchestrator["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(cumulative_orchestrator["fallback"])
        self.assertFalse(cumulative_orchestrator["runtime_sensitive"])
        self.assertFalse(cumulative_orchestrator["deployable"])
        validate_manifest(cumulative_orchestrator, expected_target_sha=self.TARGET_SHA)

        candidate_plus_orchestrator = classify(
            [
                "platform/tools/platform_orchestrator_branches.py",
                "platform/tools/platform_host_tools_candidate.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(candidate_plus_orchestrator["class"], "full")
        self.assertEqual(
            candidate_plus_orchestrator["reason"],
            "platform or workflow change requires the full deterministic suite",
        )
        self.assertFalse(candidate_plus_orchestrator["fallback"])
        self.assertTrue(candidate_plus_orchestrator["deployable"])
        validate_manifest(
            candidate_plus_orchestrator,
            expected_target_sha=self.TARGET_SHA,
            require_deployable=True,
        )

        app_plus_orchestrator = classify(
            [
                "platform/tools/platform_orchestrator_branches.py",
                "platform/apps/platform_api/app/main.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(app_plus_orchestrator["deployable"])
        self.assertFalse(app_plus_orchestrator["fallback"])
        validate_manifest(
            app_plus_orchestrator,
            expected_target_sha=self.TARGET_SHA,
            require_deployable=True,
        )

        app_with_index = classify(
            ["platform/apps/platform_api/app/main.py", "platform/docs/agent-routing.json"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(app_with_index["fallback"])
        self.assertTrue(app_with_index["deployable"])
        self.assertEqual(app_with_index["class"], "full")
        validate_manifest(app_with_index, expected_target_sha=self.TARGET_SHA)

        app_with_new_guidance = (
            "platform/apps/platform_api/app/main.py",
            ".codex/config.toml",
            ".codex/agents/new-role.toml",
            ".agents/skills/new-skill/SKILL.md",
            "platform/apps/new_area/AGENTS.md",
        )
        for guidance_path in app_with_new_guidance[1:]:
            with self.subTest(guidance_path=guidance_path):
                mixed = classify(
                    [app_with_new_guidance[0], guidance_path],
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertEqual(mixed["class"], "full")
                self.assertTrue(mixed["fallback"])
                self.assertFalse(mixed["deployable"])
                validate_manifest(mixed, expected_target_sha=self.TARGET_SHA)

        for unknown in (".codex/unknown.py", ".agents/skills/new-role/helper.py"):
            with self.subTest(unknown=unknown):
                unknown_guidance = classify(
                    ["platform/apps/platform_api/app/main.py", unknown],
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertTrue(unknown_guidance["fallback"])
                self.assertFalse(unknown_guidance["deployable"])
                self.assertEqual(unknown_guidance["class"], "full")
                validate_manifest(unknown_guidance, expected_target_sha=self.TARGET_SHA)

        # This is the exact cumulative #397 control-plane range before the
        # native-trigger follow-up. The closed family is a full-suite,
        # non-deployable candidate route so AUTO can authenticate it as a
        # baseline no-op; it does not enter the native artifact packaging
        # allowlist.
        cumulative_397_files = sorted(
            {
                ".codex/agents/executor.toml",
                ".codex/agents/frontend-reviewer.toml",
                ".codex/agents/orchestrator.toml",
                ".codex/agents/platform-explorer.toml",
                ".codex/agents/platform-qa-reviewer.toml",
                ".codex/agents/release-safety-reviewer.toml",
                ".codex/config.toml",
                ".codex/orchestrator-policy.toml",
                "AGENTS.md",
                "platform/docs/README.md",
                "platform/docs/agent-orchestration.md",
                "platform/docs/agent-routing.json",
                "platform/docs/agent-token-efficiency.md",
                "platform/docs/development-guide.md",
                "platform/docs/documentation-governance.md",
                "platform/docs/test-suite-governance.md",
                "platform/tests/test_platform_ci_classifier.py",
                "platform/tests/test_platform_orchestrator.py",
                "platform/tests/test_platform_orchestrator_branches.py",
                "platform/tests/test_platform_orchestrator_metrics.py",
                "platform/tests/test_platform_orchestrator_policy.py",
                "platform/tests/test_platform_orchestrator_state.py",
                "platform/tests/test_platform_orchestrator_tasks.py",
                "platform/tests/test_platform_verification_contract.py",
                "platform/tools/platform_ci_classifier.py",
                "platform/tools/platform_docs_check.py",
                "platform/tools/platform_orchestrator.py",
                "platform/tools/platform_orchestrator_branches.py",
                "platform/tools/platform_orchestrator_metrics.py",
                "platform/tools/platform_orchestrator_policy.py",
                "platform/tools/platform_orchestrator_state.py",
                "platform/tools/platform_orchestrator_tasks.py",
                "platform/tools/platform_test_catalog.py",
                "platform/tools/platform_verify.py",
                "platform/tools/platform_verify_contract.py",
            }
        )
        cumulative_397 = classify(
            cumulative_397_files,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(cumulative_397["class"], "full")
        self.assertEqual(cumulative_397["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(cumulative_397["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(cumulative_397["fallback"])
        self.assertFalse(cumulative_397["runtime_sensitive"])
        self.assertFalse(cumulative_397["deployable"])
        validate_manifest(cumulative_397, expected_target_sha=self.TARGET_SHA)
        cumulative_no_op = classify_cumulative_baseline(
            cumulative_397,
            cumulative_397_files,
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(cumulative_no_op),
            {"no_op": True, "runtime_required": False},
        )
        self.assertTrue(cumulative_no_op["no_op"])
        cumulative_auto = self._run_auto_deploy_manifest_contract(cumulative_397)
        self.assertEqual(cumulative_auto["route_class"], "full")
        self.assertEqual(cumulative_auto["route_candidate_packaging_only"], "true")
        self.assertEqual(cumulative_auto["route_deployable"], "false")
        self.assertEqual(cumulative_auto["route_fallback"], "false")

        # Add the first native-trigger PR files to the historical range.
        # The route remains the same non-deployable no-op because the exact
        # native build inputs were already in the closed candidate family.
        cumulative_397_with_trigger_pr = sorted(
            {
                *cumulative_397_files,
                ".github/workflows/platform-codex-archive-retention-build.yml",
                "platform/docs/codex-archive-retention.md",
                "platform/tests/test_platform_codex_archive_retention.py",
            }
        )
        cumulative_with_trigger = classify(
            cumulative_397_with_trigger_pr,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(cumulative_with_trigger["fallback"])
        self.assertFalse(cumulative_with_trigger["runtime_sensitive"])
        self.assertFalse(cumulative_with_trigger["deployable"])
        self.assertEqual(cumulative_with_trigger["reason"], CANDIDATE_PACKAGING_REASON)
        validate_manifest(cumulative_with_trigger, expected_target_sha=self.TARGET_SHA)
        self.assertTrue(
            classify_cumulative_baseline(
                cumulative_with_trigger,
                cumulative_397_with_trigger_pr,
                expected_target_sha=self.TARGET_SHA,
            )["no_op"]
        )

        # The actual six-path follow-up PR is tooling-only and remains on the
        # ordinary candidate route without entering the special mixed-guidance
        # exception.
        current_ci_only_pr = sorted(
            {
                ".github/workflows/platform-codex-archive-retention-build.yml",
                "platform/tests/test_platform_codex_archive_retention.py",
                "platform/docs/codex-archive-retention.md",
                "platform/tools/platform_ci_classifier.py",
                "platform/tests/test_platform_ci_classifier.py",
                "platform/docs/development-guide.md",
            }
        )
        cumulative_final_files = sorted(
            {*cumulative_397_with_trigger_pr, *current_ci_only_pr}
        )
        self.assertEqual(cumulative_final_files, cumulative_397_with_trigger_pr)
        cumulative_final = classify(
            cumulative_final_files,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(cumulative_final["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(cumulative_final["fallback"])
        self.assertFalse(cumulative_final["runtime_sensitive"])
        self.assertFalse(cumulative_final["deployable"])
        self.assertTrue(
            classify_cumulative_baseline(
                cumulative_final,
                cumulative_final_files,
                expected_target_sha=self.TARGET_SHA,
            )["no_op"]
        )
        current_ci_only = classify(
            current_ci_only_pr,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(current_ci_only["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(current_ci_only["fallback"])
        self.assertFalse(current_ci_only["runtime_sensitive"])
        self.assertFalse(current_ci_only["deployable"])
        validate_manifest(current_ci_only, expected_target_sha=self.TARGET_SHA)

        separate_control_plane_pr = classify(
            [
                ".codex/config.toml",
                "platform/tools/platform_orchestrator.py",
                "platform/tests/test_platform_orchestrator.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(separate_control_plane_pr["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(separate_control_plane_pr["fallback"])
        self.assertFalse(separate_control_plane_pr["runtime_sensitive"])
        self.assertFalse(separate_control_plane_pr["deployable"])
        validate_manifest(separate_control_plane_pr, expected_target_sha=self.TARGET_SHA)

        # The closed exception cannot absorb app/runtime code or new guidance
        # and helper paths. Those diffs retain the generic full fallback.
        for unsafe_path in (
            "platform/apps/platform_api/app/main.py",
            "platform/tools/platform_release_deploy.sh",
            ".codex/agents/new-role.toml",
            ".agents/skills/new-role/helper.py",
        ):
            with self.subTest(unsafe_path=unsafe_path):
                unsafe = classify(
                    [
                        ".codex/config.toml",
                        "platform/tools/platform_orchestrator.py",
                        unsafe_path,
                    ],
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertEqual(unsafe["class"], "full")
                self.assertTrue(unsafe["fallback"])
                self.assertTrue(unsafe["runtime_sensitive"])
                self.assertFalse(unsafe["deployable"])
                validate_manifest(unsafe, expected_target_sha=self.TARGET_SHA)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = self._write_production_classifier_archive(root, manifest)
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                )
            self.assertEqual(
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    allow_project_guidance=True,
                ),
                manifest,
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    require_project_guidance=True,
                ),
                manifest,
            )

        auto_route = self._run_auto_deploy_manifest_contract(manifest)
        self.assertEqual(auto_route["route_class"], "full")
        self.assertEqual(auto_route["route_deployable"], "false")
        self.assertEqual(auto_route["route_project_guidance_only"], "true")
        self.assertEqual(auto_route["route_fallback"], "false")

        no_op = classify_cumulative_baseline(
            manifest,
            files,
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(no_op),
            {"no_op": True, "runtime_required": False},
        )

        audited_701_files = sorted(
            {
                ".agents/skills/deadlock-backend-production/SKILL.md",
                ".agents/skills/platform-implementation-strategy/SKILL.md",
                ".agents/skills/platform-storage-retention/SKILL.md",
                "AGENTS.md",
                "platform/docs/README.md",
                "platform/docs/admin-console-information-architecture.md",
                "platform/docs/adr/production-host-tools-provisioning.md",
                "platform/docs/archive/performance-authenticated-html-ttfb-root-component-tree-2026-09-08.md",
                "platform/docs/archive/performance-stage-2026-09-06.md",
                "platform/docs/archive/performance-stage-request-2026-09-06.md",
                "platform/docs/backup-restore-runbook.md",
                "platform/docs/platform-roadmap.md",
                "platform/docs/platform-visual-theme.md",
                "platform/docs/release-state-machine.md",
                "platform/performance/README.md",
                "platform/performance/proposed-authenticated-html-ttfb-root-render-flush-2026-09-09.md",
            }
        )
        audited_701_manifest = classify(
            audited_701_files,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(audited_701_manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(audited_701_manifest["reason"], PROJECT_GUIDANCE_RUNTIME_REASON)
        self.assertTrue(audited_701_manifest["runtime_sensitive"])
        self.assertFalse(audited_701_manifest["deployable"])
        self.assertFalse(audited_701_manifest["fallback"])
        validate_manifest(audited_701_manifest, expected_target_sha=self.TARGET_SHA)
        with tempfile.TemporaryDirectory() as temporary:
            archive = self._write_production_classifier_archive(
                Path(temporary), audited_701_manifest
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    allow_project_guidance=True,
                ),
                audited_701_manifest,
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    require_project_guidance=True,
                    require_runtime_sensitive=True,
                ),
                audited_701_manifest,
            )
        audited_701_auto = self._run_auto_deploy_manifest_contract(audited_701_manifest)
        self.assertEqual(audited_701_auto["route_project_guidance_only"], "false")
        self.assertEqual(
            audited_701_auto["route_project_guidance_runtime_only"], "true"
        )
        self.assertEqual(audited_701_auto["route_deployable"], "false")
        audited_701_no_op = classify_cumulative_baseline(
            audited_701_manifest,
            audited_701_files,
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(audited_701_no_op),
            {"no_op": True, "runtime_required": True},
        )

        ff256f_files = sorted(
            {
                ".agents/skills/platform-code-change-verification/SKILL.md",
                ".agents/skills/platform-storage-retention/SKILL.md",
                "platform/docs/test-suite-governance.md",
            }
        )
        ff256f_manifest = classify(
            ff256f_files,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(
            ff256f_manifest["reason"], PROJECT_GUIDANCE_RUNTIME_REASON
        )
        self.assertTrue(ff256f_manifest["runtime_sensitive"])
        self.assertFalse(ff256f_manifest["deployable"])
        self.assertFalse(ff256f_manifest["fallback"])
        ff256f_no_op = classify_cumulative_baseline(
            ff256f_manifest,
            ff256f_files,
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(ff256f_no_op),
            {"no_op": True, "runtime_required": True},
        )

        audited_701_with_tool = classify(
            [*audited_701_files, "platform/tools/platform_verify.py"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(audited_701_with_tool["deployable"])
        self.assertFalse(audited_701_with_tool["runtime_sensitive"])
        self.assertFalse(audited_701_with_tool["fallback"])
        audited_701_unknown = classify(
            [*audited_701_files, ".agents/skills/unowned/SKILL.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(audited_701_unknown["fallback"])
        self.assertFalse(audited_701_unknown["deployable"])
        self.assertEqual(audited_701_unknown["reason"], PROJECT_GUIDANCE_RUNTIME_REASON)
        unknown_performance = classify(
            [*audited_701_files, "platform/performance/unreviewed-report.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(unknown_performance["fallback"])
        self.assertFalse(unknown_performance["deployable"])

        app_path = "platform/apps/platform_api/app/main.py"
        app_route = classify(
            [*files, app_path],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(app_route["deployable"])
        self.assertFalse(app_route["fallback"])
        mixed_unknown = classify(
            [*files, app_path, ".agents/skills/unowned/SKILL.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(mixed_unknown["fallback"])
        self.assertFalse(mixed_unknown["deployable"])

        cumulative_release = classify_cumulative_baseline(
            manifest,
            [*files, app_path],
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertFalse(cumulative_release["no_op"])
        self.assertTrue(cumulative_release["manifest"]["deployable"])

    def test_full_dev_push_is_the_only_deployable_route(self) -> None:
        manifest = classify(
            ["platform/apps/platform_api/app/main.py"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(manifest["class"], "full")
        self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertTrue(manifest["deployable"])
        self.assertFalse(manifest["fallback"])
        validate_manifest(
            manifest,
            expected_target_sha=self.TARGET_SHA,
            require_deployable=True,
        )
        self._assert_tournament_lifecycle_route()

    def _assert_tournament_lifecycle_route(self) -> None:
        profile = "platform/performance/profiles/tournament-lifecycle-10k-v1.json"
        classifier = [
            "platform/tools/platform_ci_classifier.py",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/docs/test-suite-governance.md",
        ]
        application = [
            profile,
            "platform/performance/README.md",
            "platform/tools/platform_production_external_fixture_qa.sh",
            ".github/workflows/platform-production-external-load.yml",
        ]
        self.assertIn(profile, RUNTIME_SENSITIVE_FILES)
        self.assertNotIn(profile, PROJECT_GUIDANCE_FILES)
        for event, branch in (("pull_request", ""), ("push", "topic"), ("push", "dev")):
            for paths, runtime, fallback in (
                (classifier, False, False),
                ([profile], True, False),
                ([profile, "platform/apps/platform_web/package.json"], True, False),
                (application, True, False),
                (classifier + application, True, False),
                ([profile.replace("v1.json", "v2.json")], True, True),
                ([*application, profile + ".bak"], True, True),
                ([*classifier, *application, "platform/performance/unreviewed.json"], True, True),
            ):
                with self.subTest(event=event, branch=branch, paths=paths):
                    route = classify(
                        paths, event=event, target_sha=self.TARGET_SHA, branch=branch,
                        same_repository_dev_pr=event == "pull_request",
                    )
                    self.assertEqual(route["class"], "full")
                    self.assertEqual(route["expected_gates"], list(FULL_GATE_IDS))
                    self.assertEqual(route["runtime_sensitive"], runtime)
                    self.assertEqual(route["fallback"], fallback)
                    deployable = branch == "dev" and runtime and not fallback
                    self.assertEqual(route["deployable"], deployable)
                    validate_manifest(route, expected_target_sha=self.TARGET_SHA, require_deployable=deployable)

        push = classify(classifier, event="push", target_sha=self.TARGET_SHA, branch="dev")
        for changes, activate in ((classifier, False), (classifier + application, True)):
            reconcile = classify_cumulative_baseline(
                push, sorted(changes), expected_target_sha=self.TARGET_SHA,
            )
            self.assertEqual(validate_cumulative_reconcile_route(reconcile), {
                "no_op": not activate, "runtime_required": activate,
            })

    def test_web_only_same_repository_pr_is_fast_but_merged_dev_is_full(self) -> None:
        files = [
            "platform/apps/platform_web/app/page.tsx",
            "platform/apps/platform_web/tests/profile.spec.ts",
        ]
        pr = classify(
            files,
            event="pull_request",
            target_sha=self.TARGET_SHA,
            branch="feature/web-copy",
            same_repository_dev_pr=True,
        )
        self.assertEqual(pr["class"], "web-pr-only")
        self.assertEqual(pr["expected_gates"], list(WEB_PR_GATE_IDS))
        self.assertFalse(pr["fallback"])
        self.assertFalse(pr["runtime_sensitive"])
        self.assertFalse(pr["deployable"])
        validate_manifest(pr, expected_target_sha=self.TARGET_SHA)

        for conservative_pr in (
            classify(
                files,
                event="pull_request",
                target_sha=self.TARGET_SHA,
                branch="feature/web-copy",
            ),
            classify(
                [*files, "platform/docs/development-guide.md"],
                event="pull_request",
                target_sha=self.TARGET_SHA,
                branch="feature/web-copy",
                same_repository_dev_pr=True,
            ),
            classify(
                ["platform/apps/platform_web/tests/support/live-engine-preflight.cjs"],
                event="pull_request",
                target_sha=self.TARGET_SHA,
                branch="feature/web-copy",
                same_repository_dev_pr=True,
            ),
        ):
            self.assertEqual(conservative_pr["class"], "full")
            self.assertEqual(conservative_pr["expected_gates"], list(FULL_GATE_IDS))
            validate_manifest(conservative_pr, expected_target_sha=self.TARGET_SHA)

        merged = classify(
            files,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
            same_repository_dev_pr=True,
        )
        self.assertEqual(merged["class"], "full")
        self.assertEqual(merged["expected_gates"], list(FULL_GATE_IDS))
        self.assertTrue(merged["deployable"])
        validate_manifest(merged, require_deployable=True)

        merge_group = classify(
            files,
            event="merge_group",
            target_sha=self.TARGET_SHA,
            branch="dev",
            same_repository_dev_pr=True,
        )
        self.assertEqual(merge_group["class"], "full")
        self.assertEqual(merge_group["expected_gates"], list(FULL_GATE_IDS))
        self.assertTrue(merge_group["fallback"])
        self.assertFalse(merge_group["deployable"])
        validate_manifest(merge_group)

        same_repo_payload = {
            "pull_request": {
                "base": {"ref": "dev", "repo": {"full_name": "StrayForest/old_sparky"}},
                "head": {"repo": {"full_name": "StrayForest/old_sparky"}},
            }
        }
        self.assertTrue(_is_same_repository_dev_pr(same_repo_payload, "StrayForest/old_sparky"))
        fork_payload = {
            "pull_request": {
                "base": {"ref": "dev", "repo": {"full_name": "StrayForest/old_sparky"}},
                "head": {"repo": {"full_name": "other/fork"}},
            }
        }
        self.assertFalse(_is_same_repository_dev_pr(fork_payload, "StrayForest/old_sparky"))

    def test_codex_archive_retention_uses_non_deployable_candidate_route(self) -> None:
        codex_files = {
            ".github/workflows/platform-codex-archive-retention-build.yml",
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
        self.assertTrue(codex_files <= CANDIDATE_PACKAGING_FILES)
        manifest = classify(
            sorted(codex_files | {"platform/docs/codex-archive-retention.md"}),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(manifest["class"], "full")
        self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(manifest["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(manifest["fallback"])
        self.assertFalse(manifest["runtime_sensitive"])
        self.assertFalse(manifest["deployable"])
        validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)

        candidate_with_guide = classify(
            sorted(codex_files | {"AGENTS.md"}),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(candidate_with_guide["class"], "full")
        self.assertEqual(candidate_with_guide["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(candidate_with_guide["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(candidate_with_guide["fallback"])
        self.assertFalse(candidate_with_guide["runtime_sensitive"])
        self.assertFalse(candidate_with_guide["deployable"])
        validate_manifest(candidate_with_guide, expected_target_sha=self.TARGET_SHA)
        with tempfile.TemporaryDirectory() as temporary:
            candidate_archive = self._write_production_classifier_archive(
                Path(temporary), candidate_with_guide
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    candidate_archive,
                    target_sha=self.TARGET_SHA,
                    require_candidate_packaging=True,
                ),
                candidate_with_guide,
            )

        mixed_runtime = classify(
            [
                ".github/workflows/platform-codex-archive-retention-build.yml",
                "platform/apps/platform_api/app/main.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(mixed_runtime["deployable"])
        self.assertFalse(mixed_runtime["fallback"])

        combined_pr = classify(
            sorted(codex_files | {"platform/tools/platform_backup_retention.py"}),
            event="pull_request",
            target_sha=self.TARGET_SHA,
            branch="feature/codex-and-backup",
        )
        self.assertEqual(combined_pr["class"], "full")
        self.assertEqual(combined_pr["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(combined_pr["reason"], "platform or workflow change requires the full deterministic suite")
        self.assertFalse(combined_pr["fallback"])
        self.assertFalse(combined_pr["deployable"])
        validate_manifest(combined_pr, expected_target_sha=self.TARGET_SHA)

        combined_dev_push = classify(
            sorted(codex_files | {"platform/tools/platform_backup_retention.py"}),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(combined_dev_push["class"], "full")
        self.assertEqual(combined_dev_push["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(combined_dev_push["reason"], "platform or workflow change requires the full deterministic suite")
        self.assertFalse(combined_dev_push["fallback"])
        self.assertTrue(combined_dev_push["deployable"])
        validate_manifest(
            combined_dev_push,
            expected_target_sha=self.TARGET_SHA,
            require_deployable=True,
        )

    def _assert_nonactivating_c_pr(self) -> None:
        controls = HOST_TOOLS_C_PR_REQUIRED
        self.assertEqual(controls, {
            "platform/tools/platform_release_systemd_state.py",
            "platform/tools/platform_workflow_input_guard.py",
            "platform/tools/platform_workflow_remote_dispatch.py",
            "platform/tests/test_platform_release_systemd_state.py",
            "platform/tests/test_platform_remote_workflow_guards.py",
        })
        pin = {"platform/contracts/host_tools_pin.json"}
        proof = HOST_TOOLS_C_PR_PROOF
        full = controls | HOST_TOOLS_C_PR_COMPANIONS
        self.assertFalse(is_host_tools_c_pr(sorted(pin)))
        self.assertFalse(_is_host_tools_c_bootstrap_only(sorted(pin)))
        pin_push = classify(sorted(pin), event="push", branch="dev", target_sha=self.TARGET_SHA)
        self.assertEqual(pin_push["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertEqual(pin_push["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(pin_push["fallback"] or pin_push["deployable"])
        for paths in (controls, full):
            manifest = classify(sorted(paths), event="pull_request", target_sha=self.TARGET_SHA)
            self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
            self.assertEqual(manifest["reason"], CANDIDATE_PACKAGING_REASON)
            self.assertFalse(manifest["runtime_sensitive"] or manifest["deployable"] or manifest["fallback"])
            with tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary) / "output"
                _write_github_output(output, manifest)
                self.assertIn("host_tools_c_pr_only=true\n", output.read_text())
            for extra in (
                pin, proof, {"platform/tools/platform_host_tools_pin.py"},
                {"platform/apps/other.py"}, {"platform/docs/other.md"}, {"AGENTS.md"},
            ):
                with self.subTest(extra=extra):
                    self.assertFalse(is_host_tools_c_pr(sorted(paths | extra)))
            for path in controls:
                self.assertFalse(is_host_tools_c_pr(sorted(paths - {path})))
            for latest, cumulative, activation in (
                (proof, proof, False), (paths, proof | paths, False),
                (pin, paths | pin, True), (pin, proof | paths | pin, True),
            ):
                with self.subTest(latest=latest, cumulative=cumulative):
                    push = classify(sorted(latest), event="push", branch="dev", target_sha=self.TARGET_SHA)
                    route = classify_cumulative_baseline(
                        push, sorted(cumulative), expected_target_sha=self.TARGET_SHA,
                    )
                    self.assertEqual(validate_cumulative_reconcile_route(route), {
                        "no_op": not activation, "runtime_required": activation,
                    })
                    self.assertEqual(route["manifest"]["deployable"], activation)
                    self.assertFalse(route["manifest"]["fallback"])
                    self.assertEqual(route["manifest"]["expected_gates"], list(FULL_GATE_IDS))
            mixed = classify(sorted(paths | pin), event="pull_request", target_sha=self.TARGET_SHA)
            self.assertTrue(mixed["runtime_sensitive"])
            self.assertFalse(_is_host_tools_c_bootstrap_only(mixed["files"]))
            mixed_push = classify_cumulative_baseline_paths(
                sorted(paths | pin | proof | {"platform/apps/other.py"}), target_sha=self.TARGET_SHA,
            )
            self.assertTrue(mixed_push["runtime_sensitive"] and mixed_push["deployable"])
        workflow = SECURITY_WORKFLOW.read_text()
        self.assertEqual(host_tools_pin_verification_issues(workflow), [])
        for marker in (
            "needs.classifier.outputs.trusted_base_sha == github.event.pull_request.base.sha",
            "github.event.pull_request.head.repo.full_name == 'StrayForest/old_sparky'",
            "needs.classifier.outputs.host_tools_c_pr_only == 'true'",
            'git show "$TRUSTED_BASE:platform/tools/$tool.py"',
            'python3 -I -B "$trusted/platform/tools/platform_host_tools_candidate.py" validate-c-pr',
            '--event "$GITHUB_EVENT_PATH" --source-root "$GITHUB_WORKSPACE"',
        ):
            with self.subTest(marker=marker):
                self.assertTrue(host_tools_pin_verification_issues(workflow.replace(marker, "true")))

    def _assert_systemd_c_pr(self) -> None:
        source = {
            "platform/tools/platform_release_systemd_state.py",
            "platform/tests/test_platform_release_systemd_state.py",
            "platform/docs/deployment-runbook.md",
        }
        pin = {"platform/contracts/host_tools_pin.json"}
        release = {
            ".github/workflows/platform-production-deploy.yml",
            "platform/tools/platform_candidate_baseline_materializer.py",
            "platform/tools/platform_candidate_baseline_materializer.sh",
            "platform/tools/platform_incident_deploy_baseline.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tests/test_platform_candidate_workflow_contract.py",
            "platform/tests/test_platform_incident_deploy_baseline.py",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/docs/deployment-runbook.md",
        }
        self.assertTrue(is_host_tools_c_pr(sorted(source)))
        for path in source:
            with self.subTest(path=path):
                self.assertFalse(is_host_tools_c_pr(sorted(source - {path})))
                self.assertFalse(is_host_tools_c_pr([*sorted(source), path]))
        for extra in (
            pin | release | HOST_TOOLS_C_PR_PROOF | HOST_TOOLS_C_PR_COMPANIONS
            | HOST_TOOLS_C_PR_REQUIRED | {"AGENTS.md", "platform/apps/other.py", "platform/docs/other.md"}
        ) - source:
            with self.subTest(extra=extra):
                self.assertFalse(is_host_tools_c_pr(sorted(source | {extra})))

        for event in ("pull_request", "push"):
            for paths in (source, release):
                with self.subTest(event=event, paths=paths):
                    manifest = classify(sorted(paths), event=event, branch="dev", target_sha=self.TARGET_SHA)
                    validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)
                    self.assertEqual(manifest["class"], "full")
                    self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
                    self.assertFalse(manifest["fallback"])
                    self.assertEqual(manifest["runtime_sensitive"], paths == release)
                    self.assertEqual(manifest["deployable"], paths == release and event == "push")
                    with tempfile.TemporaryDirectory() as temporary:
                        output = Path(temporary) / "output"
                        _write_github_output(output, manifest)
                        flags = dict(line.split("=", 1) for line in output.read_text().splitlines())
                    self.assertEqual(flags["host_tools_c_bootstrap_only"], str(paths == source).lower())
                    self.assertEqual(flags["host_tools_c_pr_only"], str(paths == source and event == "pull_request").lower())
                    if event == "push":
                        auto = self._run_auto_deploy_manifest_contract(manifest)
                        self.assertEqual(auto["route_candidate_packaging_only"], str(paths == source).lower())
                        self.assertEqual(auto["route_deployable"], str(paths == release).lower())

        # An already deployed baseline fix leaves only recovery paths in C+P.
        # Never absorb an outstanding deployment into a source proof.
        for latest, cumulative, no_op in (
            (source, source, True),
            (pin, source | pin, True),
            (source, release | source, False),
            (pin, release | source | pin, False),
        ):
            with self.subTest(latest=latest, cumulative=cumulative):
                push = classify(sorted(latest), event="push", branch="dev", target_sha=self.TARGET_SHA)
                route = classify_cumulative_baseline(push, sorted(cumulative), expected_target_sha=self.TARGET_SHA)
                self.assertEqual(validate_cumulative_reconcile_route(route), {
                    "no_op": no_op, "runtime_required": not no_op,
                })
        historical = classify_cumulative_baseline_paths(
            sorted(HOST_TOOLS_C_PR_PROOF | source), target_sha=self.TARGET_SHA,
        )
        self.assertTrue(historical["deployable"])

    def _assert_deploy_smoke_c_pr(self) -> None:
        source = {
            "platform/tools/platform_deploy_smoke_impl.py",
            "platform/tests/test_platform_deploy_smoke.py",
            "platform/tools/platform_test_catalog.py",
            "platform/docs/deployment-runbook.md",
        }
        verifier = {
            "platform/tools/platform_ci_classifier.py",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_host_tools_bundle.py",
            "platform/docs/adr/production-host-tools-provisioning.md",
        }
        pin = {"platform/contracts/host_tools_pin.json"}
        app = {"platform/apps/platform_web/proxy.ts", "platform/tools/platform_live_qa_guard.py"}
        self.assertEqual(HOST_TOOLS_C_PR_DEPLOY_SMOKE, source)
        self.assertTrue(is_host_tools_c_pr(sorted(source)))
        for path in source:
            with self.subTest(path=path):
                self.assertFalse(is_host_tools_c_pr(sorted(source - {path})))
                self.assertFalse(is_host_tools_c_pr([*sorted(source), path]))
        for extra in (
            pin | app | HOST_TOOLS_C_PR_PROOF | HOST_TOOLS_C_PR_SYSTEMD | HOST_TOOLS_C_PR_REQUIRED
            | HOST_TOOLS_C_PR_COMPANIONS | {"AGENTS.md", "platform/docs/other.md", "platform/tools/platform_host_tools_pin.py"}
        ) - source:
            with self.subTest(extra=extra):
                self.assertFalse(is_host_tools_c_pr(sorted(source | {extra})))

        for paths in (verifier, source, verifier | source):
            for event in ("pull_request", "push"):
                with self.subTest(files=paths, event=event):
                    manifest = classify(sorted(paths), event=event, branch="dev", target_sha=self.TARGET_SHA)
                    validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)
                    self.assertEqual(manifest["class"], "full")
                    self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
                    self.assertEqual(manifest["reason"], CANDIDATE_PACKAGING_REASON)
                    self.assertFalse(manifest["deployable"] or manifest["runtime_sensitive"] or manifest["fallback"])
                    with tempfile.TemporaryDirectory() as temporary:
                        output = Path(temporary) / "output"
                        _write_github_output(output, manifest)
                        flags = dict(line.split("=", 1) for line in output.read_text().splitlines())
                    self.assertEqual(flags["host_tools_c_pr_only"], str(paths == source and event == "pull_request").lower())
        for latest, paths in ((verifier, verifier), (source, verifier | source)):
            with self.subTest(latest=latest, cumulative=paths):
                push = classify(sorted(latest), event="push", branch="dev", target_sha=self.TARGET_SHA)
                route = classify_cumulative_baseline(push, sorted(paths), expected_target_sha=self.TARGET_SHA)
                self.assertEqual(validate_cumulative_reconcile_route(route), {"no_op": True, "runtime_required": False})

        # The original dispatcher verifier exception must not absorb a smoke or app release.
        for paths in (HOST_TOOLS_C_PR_PROOF | source, verifier | source | pin, verifier | source | pin | app):
            with self.subTest(files=paths):
                self.assertFalse(is_host_tools_c_pr(sorted(paths)))
                cumulative = classify_cumulative_baseline_paths(sorted(paths), target_sha=self.TARGET_SHA)
                self.assertEqual(cumulative["expected_gates"], list(FULL_GATE_IDS))
                self.assertTrue(cumulative["deployable"])
                self.assertFalse(cumulative["fallback"])
                self.assertEqual(cumulative["runtime_sensitive"], app <= paths)

    def test_candidate_packaging_is_full_ci_but_non_deployable_for_pr_and_push(self) -> None:
        self._assert_nonactivating_c_pr()
        self._assert_systemd_c_pr()
        self._assert_deploy_smoke_c_pr()
        candidate_files = {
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
        self.assertEqual(CANDIDATE_PACKAGING_FILES, candidate_files)
        files = sorted(
            candidate_files
            | {
                "platform/docs/CURRENT.md",
                "platform/docs/README.md",
                "platform/docs/adr/production-host-tools-provisioning.md",
                "platform/docs/deployment-runbook.md",
                "platform/docs/test-suite-governance.md",
            }
        )
        manifests = {
            event: classify(
                files,
                event=event,
                target_sha=self.TARGET_SHA,
                branch="dev" if event == "push" else "feature/candidate",
            )
            for event in ("pull_request", "push")
        }

        for event, manifest in manifests.items():
            with self.subTest(event=event):
                self.assertEqual(manifest["class"], "full")
                self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
                self.assertFalse(manifest["fallback"])
                self.assertFalse(manifest["deployable"])
                self.assertFalse(manifest["runtime_sensitive"])
                self.assertEqual(manifest["reason"], CANDIDATE_PACKAGING_REASON)
                validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)

        tampered = dict(manifests["push"])
        tampered["deployable"] = True
        tampered["digest"] = manifest_digest(tampered)
        with self.assertRaises(ClassifierError):
            validate_manifest(tampered)

    def test_host_tools_provisioning_is_full_ci_and_non_runtime_for_c_then_p_is_separate(self) -> None:
        expected_c = {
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
            ".github/attestations/actionlint-1.7.12-linux-amd64.jsonl",
            ".github/attestations/sigstore-trusted-root.jsonl",
            ".github/workflows/platform-production-autodeploy.yml",
            ".github/workflows/platform-production-backup.yml",
            ".github/workflows/platform-production-deploy.yml",
            ".github/workflows/platform-security.yml",
            ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
            ".github/workflows/platform-production-release-recover.yml",
            "platform/tests/test_platform_backup_probe_workflow_contract.py",
            "platform/tests/test_platform_recovery_workflow_caller.py",
        }
        self.assertEqual(HOST_TOOLS_PROVISIONING_FILES, expected_c)
        publisher_companion = (
            ".github/workflows/platform-production-recovery-bootstrap-publish.yml"
        )
        lock_companion = "platform/apps/platform_web/package-lock.json"
        self.assertEqual(HOST_TOOLS_C_LOCK_COMPANION_PATH, lock_companion)
        self.assertEqual(HOST_TOOLS_C_LOCK_COMPANION_FILES, {lock_companion})
        self.assertEqual(
            HOST_TOOLS_C_ROUTE_COMPANION_FILES, {publisher_companion}
        )
        p12_installed_tools_test = "platform/tests/test_platform_p12_installed_tools.py"
        self.assertEqual(HOST_TOOLS_C2_TEST_COMPANION_FILES, {p12_installed_tools_test})
        self.assertEqual(
            HOST_TOOLS_C2_CLOSURE_TRIGGER_FILES,
            {
                "platform/tools/platform_release_deploy.sh",
                "platform/tools/platform_release_systemd_state.py",
            },
        )
        pin = json.loads(
            (REPO_ROOT / "platform/contracts/host_tools_pin.json").read_text(encoding="ascii")
        )
        pinned_source_paths = {item["path"] for item in pin["closure"]}
        self.assertTrue(HOST_TOOLS_C2_CLOSURE_TRIGGER_FILES <= pinned_source_paths)
        self.assertNotIn(publisher_companion, HOST_TOOLS_PROVISIONING_FILES)
        self.assertNotIn(lock_companion, HOST_TOOLS_PROVISIONING_FILES)
        self.assertFalse(_is_host_tools_provisioning_only([
            "platform/tools/platform_install_nginx.py",
            "platform/tools/platform_release_rollback.sh",
            ".github/workflows/platform-production-deploy.yml",
        ]))
        for p_only in (
            ".github/workflows/platform-host-tools-candidate.yml",
            "platform/contracts/host_tools_pin.json",
            "platform/tools/platform_candidate_acceptance.py",
            "platform/tools/platform_candidate_baseline.py",
            "platform/tools/platform_candidate_qa_fixtures.py",
        ):
            self.assertNotIn(p_only, HOST_TOOLS_PROVISIONING_FILES)
        files = sorted(HOST_TOOLS_PROVISIONING_FILES | {"platform/docs/deployment-runbook.md"})
        manifest = classify(
            files,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(manifest["class"], "full")
        self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(manifest["deployable"])
        self.assertFalse(manifest["fallback"])
        self.assertFalse(manifest["runtime_sensitive"])
        self.assertEqual(manifest["reason"], CANDIDATE_PACKAGING_REASON)
        validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)

        production_provenance_change = [
            ".github/actions/platform-release-build/action.yml",
            ".github/attestations/actionlint-1.7.12-linux-amd64.jsonl",
            ".github/attestations/sigstore-trusted-root.jsonl",
            ".github/workflows/platform-production-autodeploy.yml",
            ".github/workflows/platform-production-backup.yml",
            ".github/workflows/platform-production-deploy.yml",
            ".github/workflows/platform-security.yml",
            "platform/tests/test_platform_backup_probe_workflow_contract.py",
            "platform/tests/test_platform_candidate_acceptance_receipt.py",
            "platform/tests/test_platform_candidate_workflow_contract.py",
            "platform/tests/test_platform_host_tools_bundle.py",
            "platform/tests/test_platform_live_qa_wrappers.py",
            "platform/tests/test_platform_recovery_workflow_caller.py",
            "platform/tests/test_platform_release_build_contract.py",
            "platform/tests/test_platform_secret_job_isolation.py",
            "platform/tests/test_platform_storage_maintenance.py",
            "platform/apps/platform_web/tests/smoke/auth-lifecycle-e2e.spec.ts",
            "platform/tests/test_platform_verification_contract.py",
            "platform/tools/platform_host_tools_bundle.py",
            "platform/tools/platform_host_tools_provision_operator.py",
            "platform/tools/platform_workflow_input_guard.py",
            "platform/tools/platform_verify_contract.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tools/platform_test_catalog.py",
        ]
        production_provenance_manifest = classify(
            production_provenance_change,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_host_tools_provisioning_only(production_provenance_change))
        self.assertEqual(production_provenance_manifest["class"], "full")
        self.assertEqual(production_provenance_manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(production_provenance_manifest["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(production_provenance_manifest["deployable"])
        self.assertFalse(production_provenance_manifest["runtime_sensitive"])
        self.assertFalse(production_provenance_manifest["fallback"])
        mixed_provenance_app = classify(
            (*production_provenance_change, "platform/apps/platform_web/package.json"),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertNotEqual(mixed_provenance_app["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertTrue(mixed_provenance_app["deployable"])
        self.assertTrue(mixed_provenance_app["runtime_sensitive"])

        c22_paths = {
            "platform/docs/CURRENT.md",
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/docs/deployment-runbook.md",
            "platform/docs/release-state-machine.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_candidate_acceptance_receipt.py",
            "platform/tests/test_platform_candidate_deploy_lifecycle.py",
            "platform/tests/test_platform_candidate_release_gate_transaction.py",
            "platform/tests/test_platform_candidate_rollback_lifecycle.py",
            "platform/tests/test_platform_deploy_smoke.py",
            "platform/tests/test_platform_install_nginx.py",
            "platform/tests/test_platform_nginx_public_gate.py",
            "platform/tests/test_platform_release_recovery_boundaries.py",
            "platform/tools/platform_candidate_acceptance_receipt.py",
            "platform/tools/platform_candidate_host_smoke.py",
            "platform/tools/platform_deploy_smoke_impl.py",
            "platform/tools/platform_install_nginx.py",
            "platform/tools/platform_nginx_public_gate.py",
            "platform/tools/platform_release_deploy.sh",
            "platform/tools/platform_release_preflight.sh",
            "platform/tools/platform_release_transaction.py",
            "platform/tools/platform_test_catalog.py",
        }
        c22_path_list = sorted(c22_paths)
        c22_manifest = classify(
            c22_path_list,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_host_tools_provisioning_only(c22_path_list))
        self.assertTrue(_is_host_tools_c_bootstrap_only(c22_path_list))
        self.assertEqual(c22_manifest["class"], "full")
        self.assertEqual(c22_manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(c22_manifest["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(c22_manifest["runtime_sensitive"])
        self.assertFalse(c22_manifest["deployable"])
        self.assertFalse(c22_manifest["fallback"])
        validate_manifest(c22_manifest, expected_target_sha=self.TARGET_SHA)

        actual_c32_range = [
            "platform/docs/deployment-runbook.md",
            "platform/tests/test_platform_candidate_deploy_lifecycle.py",
            "platform/tools/platform_release_deploy.sh",
            "platform/tools/platform_release_preflight.sh",
        ]
        actual_c32_manifest = classify(
            actual_c32_range,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_host_tools_provisioning_only(actual_c32_range))
        self.assertTrue(_is_host_tools_c_bootstrap_only(actual_c32_range))
        self.assertEqual(actual_c32_manifest["class"], "full")
        self.assertEqual(actual_c32_manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(actual_c32_manifest["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(actual_c32_manifest["runtime_sensitive"])
        self.assertFalse(actual_c32_manifest["deployable"])
        self.assertFalse(actual_c32_manifest["fallback"])
        self.assertNotIn("host_tools_c_bootstrap_only", actual_c32_manifest)
        validate_manifest(actual_c32_manifest, expected_target_sha=self.TARGET_SHA)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "github-output"
            _write_github_output(output, actual_c32_manifest)
            values = dict(
                line.split("=", 1)
                for line in output.read_text(encoding="utf-8").splitlines()
            )
        self.assertEqual(values["host_tools_c_bootstrap_only"], "true")

        generic_candidate_manifest = classify(
            ["platform/tools/platform_orchestrator.py"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "github-output"
            _write_github_output(output, generic_candidate_manifest)
            values = dict(
                line.split("=", 1)
                for line in output.read_text(encoding="utf-8").splitlines()
            )
        self.assertEqual(values["host_tools_c_bootstrap_only"], "false")

        p12_c2_range = [
            *sorted(HOST_TOOLS_C2_CLOSURE_TRIGGER_FILES),
            p12_installed_tools_test,
            "platform/tools/platform_ci_classifier.py",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/docs/test-suite-governance.md",
        ]
        p12_c2_manifest = classify(
            p12_c2_range,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_host_tools_provisioning_only(p12_c2_range))
        self.assertTrue(_is_host_tools_c_bootstrap_only(p12_c2_range))
        self.assertEqual(p12_c2_manifest["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertEqual(p12_c2_manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(p12_c2_manifest["deployable"])
        self.assertFalse(p12_c2_manifest["fallback"])

        p12_alone = classify(
            [p12_installed_tools_test],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(_is_host_tools_provisioning_only([p12_installed_tools_test]))
        self.assertFalse(_is_host_tools_c_bootstrap_only([p12_installed_tools_test]))
        self.assertTrue(_is_recovery_bootstrap_only([p12_installed_tools_test]))
        self.assertEqual(p12_alone["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(p12_alone["deployable"])

        p12_with_neighboring_tool_test = [
            p12_installed_tools_test,
            "platform/tests/test_platform_host_tools_bundle.py",
        ]
        neighboring_test_route = classify(
            p12_with_neighboring_tool_test,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(_is_host_tools_c_bootstrap_only(p12_with_neighboring_tool_test))
        self.assertEqual(neighboring_test_route["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(neighboring_test_route["deployable"])

        p12_with_other_test = [
            p12_installed_tools_test,
            "platform/tests/test_platform_task_scratch.py",
        ]
        other_test_route = classify(
            p12_with_other_test,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(_is_host_tools_c_bootstrap_only(p12_with_other_test))
        self.assertTrue(other_test_route["deployable"])
        self.assertFalse(other_test_route["fallback"])

        p12_c2_unknown = classify(
            [*p12_c2_range, "unreviewed/controller.yml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(
            _is_host_tools_c_bootstrap_only(
                [*p12_c2_range, "unreviewed/controller.yml"]
            )
        )
        self.assertTrue(p12_c2_unknown["fallback"])
        self.assertFalse(p12_c2_unknown["deployable"])

        app_package_path = "platform/apps/platform_web/package.json"
        p12_c2_app = classify(
            [*p12_c2_range, app_package_path],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        app_package_only = classify(
            [app_package_path],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(
            _is_host_tools_c_bootstrap_only(
                [*p12_c2_range, app_package_path]
            )
        )
        self.assertTrue(p12_c2_app["deployable"])
        self.assertEqual(p12_c2_app["runtime_sensitive"], app_package_only["runtime_sensitive"])
        self.assertFalse(p12_c2_app["runtime_sensitive"])

        runtime_sensitive_app_path = (
            "platform/apps/platform_web/tests/support/live-engine-preflight.cjs"
        )
        p12_c2_runtime_sensitive_app = classify(
            [*p12_c2_range, runtime_sensitive_app_path],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        runtime_sensitive_app_only = classify(
            [runtime_sensitive_app_path],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(p12_c2_runtime_sensitive_app["deployable"])
        self.assertEqual(
            p12_c2_runtime_sensitive_app["runtime_sensitive"],
            runtime_sensitive_app_only["runtime_sensitive"],
        )
        self.assertTrue(p12_c2_runtime_sensitive_app["runtime_sensitive"])

        c22_recovery_overlap = (
            "platform/tools/platform_deploy_smoke_impl.py",
            "platform/tools/platform_install_nginx.py",
            "platform/tests/test_platform_install_nginx.py",
        )
        c22_overlap_manifest = classify(
            c22_recovery_overlap,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_recovery_bootstrap_only(c22_recovery_overlap))
        self.assertTrue(_is_host_tools_provisioning_only(c22_recovery_overlap))
        self.assertTrue(_is_host_tools_c_bootstrap_only(c22_recovery_overlap))
        self.assertEqual(c22_overlap_manifest["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(c22_overlap_manifest["runtime_sensitive"])
        self.assertFalse(c22_overlap_manifest["deployable"])
        c22_published_overlap = classify(
            (*c22_recovery_overlap, publisher_companion),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(
            _is_recovery_bootstrap_only((*c22_recovery_overlap, publisher_companion))
        )
        self.assertTrue(
            _is_host_tools_provisioning_only((*c22_recovery_overlap, publisher_companion))
        )
        self.assertFalse(
            _is_host_tools_c_bootstrap_only((*c22_recovery_overlap, publisher_companion))
        )
        self.assertEqual(c22_published_overlap["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(c22_published_overlap["fallback"])
        self.assertFalse(c22_published_overlap["deployable"])

        near_sibling = (*c22_recovery_overlap, "platform/tools/platform_deploy_smoke_helpers.py")
        self.assertFalse(_is_host_tools_provisioning_only(near_sibling))
        self.assertFalse(_is_host_tools_c_bootstrap_only(near_sibling))
        near_sibling_manifest = classify(
            near_sibling,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertNotEqual(near_sibling_manifest["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertTrue(near_sibling_manifest["deployable"])

        mixed_app = sorted(
            c22_paths
            | {
                "platform/apps/platform_web/package.json",
                "platform/tools/platform_build_release.sh",
            }
        )
        self.assertFalse(_is_host_tools_provisioning_only(mixed_app))
        self.assertFalse(_is_host_tools_c_bootstrap_only(mixed_app))
        mixed_app_manifest = classify(
            mixed_app,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertNotEqual(mixed_app_manifest["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertTrue(mixed_app_manifest["deployable"])
        self.assertTrue(mixed_app_manifest["runtime_sensitive"])

        publisher_only = classify(
            [publisher_companion],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(_is_host_tools_provisioning_only([publisher_companion]))
        self.assertFalse(_is_host_tools_c_bootstrap_only([publisher_companion]))
        self.assertTrue(_is_recovery_bootstrap_only([publisher_companion]))
        self.assertEqual(publisher_only["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(publisher_only["deployable"])

        historic_c_overlaps = (
            ("platform/tools/platform_deploy_baseline.py",),
            (
                "platform/tests/test_platform_workflow_provenance.py",
                "platform/tools/platform_deploy_baseline.py",
            ),
        )
        for overlap_paths in historic_c_overlaps:
            with self.subTest(historic_c_overlap=overlap_paths):
                overlap = classify(
                    overlap_paths,
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                # The runner-side baseline consumer is a recovery companion,
                # not a bundle trigger; only its paired recovery provenance
                # contract supplies a recovery primary path.
                self.assertEqual(
                    _is_recovery_bootstrap_only(overlap_paths),
                    "platform/tests/test_platform_workflow_provenance.py" in overlap_paths,
                )
                self.assertTrue(_is_host_tools_provisioning_only(overlap_paths))
                self.assertTrue(_is_host_tools_c_bootstrap_only(overlap_paths))
                self.assertEqual(overlap["reason"], CANDIDATE_PACKAGING_REASON)
                self.assertEqual(overlap["expected_gates"], list(FULL_GATE_IDS))
                self.assertFalse(overlap["fallback"])
                self.assertFalse(overlap["runtime_sensitive"])
                self.assertFalse(overlap["deployable"])

        triggerless_recovery_paths = (
            "platform/tools/platform_deploy_baseline.py",
            "platform/tests/test_platform_workflow_provenance.py",
            publisher_companion,
        )
        triggerless_recovery = classify(
            triggerless_recovery_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_recovery_bootstrap_only(triggerless_recovery_paths))
        self.assertTrue(
            _is_host_tools_provisioning_only(triggerless_recovery_paths)
        )
        self.assertFalse(_is_host_tools_c_bootstrap_only(triggerless_recovery_paths))
        self.assertEqual(
            triggerless_recovery["reason"], RECOVERY_BOOTSTRAP_REASON
        )
        self.assertFalse(triggerless_recovery["fallback"])
        self.assertFalse(triggerless_recovery["deployable"])

        recovery_incremental_paths = (
            ".github/workflows/platform-production-recovery-bootstrap-build.yml",
            "platform/docs/deployment-runbook.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_deploy_baseline.py",
            "platform/tools/platform_production_classifier_artifact.py",
        )
        recovery_incremental = classify(
            recovery_incremental_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_recovery_bootstrap_only(recovery_incremental_paths))
        self.assertFalse(_is_host_tools_c_bootstrap_only(recovery_incremental_paths))
        self.assertEqual(
            recovery_incremental["reason"], RECOVERY_BOOTSTRAP_REASON
        )
        self.assertFalse(recovery_incremental["fallback"])
        self.assertFalse(recovery_incremental["deployable"])

        companion_manifest = classify(
            sorted(set(files) | {publisher_companion}),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_host_tools_provisioning_only(companion_manifest["files"]))
        self.assertTrue(_is_host_tools_c_bootstrap_only(companion_manifest["files"]))
        self.assertEqual(companion_manifest["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(companion_manifest["runtime_sensitive"])
        self.assertFalse(companion_manifest["deployable"])
        validate_manifest(companion_manifest, expected_target_sha=self.TARGET_SHA)

        lock_companion_manifest = classify(
            sorted(set(files) | {lock_companion}),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(
            _is_host_tools_provisioning_only(lock_companion_manifest["files"])
        )
        self.assertTrue(
            _is_host_tools_c_bootstrap_only(lock_companion_manifest["files"])
        )
        self.assertEqual(
            lock_companion_manifest["reason"], CANDIDATE_PACKAGING_REASON
        )
        self.assertEqual(
            lock_companion_manifest["expected_gates"], list(FULL_GATE_IDS)
        )
        self.assertFalse(lock_companion_manifest["fallback"])
        self.assertFalse(lock_companion_manifest["runtime_sensitive"])
        self.assertFalse(lock_companion_manifest["deployable"])
        lock_cumulative = classify_cumulative_baseline(
            manifest,
            sorted(set(files) | {lock_companion}),
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(lock_cumulative),
            {"no_op": True, "runtime_required": False},
        )

        lock_only = classify(
            [lock_companion],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(_is_host_tools_provisioning_only([lock_companion]))
        self.assertFalse(_is_host_tools_c_bootstrap_only([lock_companion]))
        self.assertNotEqual(lock_only["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertTrue(lock_only["deployable"])

        package_manifest_path = "platform/apps/platform_web/package.json"
        for excluded_companion_mix in (
            [*files, lock_companion, package_manifest_path],
            [*files, lock_companion, "platform/contracts/host_tools_pin.json"],
        ):
            with self.subTest(excluded_companion_mix=excluded_companion_mix[-1]):
                self.assertFalse(
                    _is_host_tools_provisioning_only(excluded_companion_mix)
                )
                self.assertFalse(
                    _is_host_tools_c_bootstrap_only(excluded_companion_mix)
                )
                ordinary = classify(
                    excluded_companion_mix,
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertNotEqual(ordinary["reason"], CANDIDATE_PACKAGING_REASON)
                self.assertTrue(ordinary["deployable"])

        c_baseline_route = classify_cumulative_baseline(
            manifest, files, expected_target_sha=self.TARGET_SHA
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(c_baseline_route),
            {"no_op": True, "runtime_required": False},
        )

        c18_complete_paths = [
            ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
            "platform/docs/CURRENT.md",
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/docs/release-state-machine.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_host_tools_bundle.py",
            "platform/tests/test_platform_live_qa_runtime_install.py",
            "platform/tests/test_platform_release_recovery_boundaries.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_host_tools_pin.py",
            "platform/tools/platform_live_qa_runtime_install.py",
            "platform/tools/platform_release_rollback.sh",
        ]
        c18_incremental = classify(
            c18_complete_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(c18_incremental["files"], sorted(c18_complete_paths))
        self.assertEqual(c18_incremental["class"], "full")
        self.assertEqual(c18_incremental["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(c18_incremental["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(c18_incremental["fallback"])
        self.assertFalse(c18_incremental["runtime_sensitive"])
        self.assertFalse(c18_incremental["deployable"])
        validate_manifest(c18_incremental, expected_target_sha=self.TARGET_SHA)

        c18_cumulative = classify_cumulative_baseline(
            c18_incremental,
            c18_complete_paths,
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertTrue(c18_cumulative["no_op"])
        self.assertEqual(
            validate_cumulative_reconcile_route(c18_cumulative),
            {"no_op": True, "runtime_required": False},
        )
        c18_cumulative_manifest = c18_cumulative["manifest"]
        self.assertIsInstance(c18_cumulative_manifest, dict)
        self.assertEqual(c18_cumulative_manifest["files"], sorted(c18_complete_paths))
        self.assertEqual(c18_cumulative_manifest["class"], "full")
        self.assertEqual(
            c18_cumulative_manifest["expected_gates"], list(FULL_GATE_IDS)
        )
        self.assertEqual(
            c18_cumulative_manifest["reason"], CANDIDATE_PACKAGING_REASON
        )
        self.assertFalse(c18_cumulative_manifest["fallback"])
        self.assertFalse(c18_cumulative_manifest["runtime_sensitive"])
        self.assertFalse(c18_cumulative_manifest["deployable"])
        c18_auto = self._run_auto_deploy_manifest_contract(c18_cumulative_manifest)
        self.assertEqual(c18_auto["route_class"], "full")
        self.assertEqual(c18_auto["route_deployable"], "false")
        self.assertEqual(c18_auto["route_candidate_packaging_only"], "true")
        self.assertEqual(c18_auto["route_recovery_bootstrap_only"], "false")
        self.assertEqual(c18_auto["route_fallback"], "false")
        self.assertEqual(c18_auto["route_reason"], CANDIDATE_PACKAGING_REASON)

        with_activation = classify(
            files + [".github/workflows/platform-host-tools-candidate.yml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(with_activation["deployable"])
        self.assertTrue(with_activation["runtime_sensitive"])
        self.assertFalse(_is_host_tools_provisioning_only(
            files + [".github/workflows/platform-host-tools-candidate.yml"]
        ))
        validate_manifest(with_activation, expected_target_sha=self.TARGET_SHA)

    def test_pr117_first_parent_push_and_pr_ranges_generate_non_deployable_manifest(self) -> None:
        # A bounded synthetic graph preserves the exact historical PR117 path
        # set and push/PR merge-parent semantics without requiring a full clone
        # inside the isolated release-test checkout.
        with tempfile.TemporaryDirectory(prefix="pr117-classifier-graph-", dir="/tmp") as temporary:
            fixture_repo = Path(temporary) / "repo"
            fixture_repo.mkdir()
            subprocess.run(
                ["git", "init", "--quiet", "--initial-branch=dev", str(fixture_repo)],
                check=True,
                capture_output=True,
                text=True,
            )

            def fixture_git(*args: str, input_bytes: bytes | None = None) -> bytes:
                result = subprocess.run(
                    ["git", "-C", str(fixture_repo), *args],
                    input=input_bytes,
                    check=True,
                    capture_output=True,
                )
                return result.stdout.strip()

            fixture_git("config", "user.name", "OldSparky Test")
            fixture_git("config", "user.email", "oldsparky-test@example.invalid")
            base_tree = fixture_git("mktree", input_bytes=b"").decode("ascii")
            base_sha = fixture_git("commit-tree", base_tree, "-m", "PR117 fixture base").decode("ascii")
            for relative in sorted(PR117_CHANGED_FILES):
                path = fixture_repo / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"bounded PR117 source fixture\n")
            fixture_git("add", "--all")
            head_tree = fixture_git("write-tree").decode("ascii")
            head_sha = fixture_git(
                "commit-tree", head_tree, "-p", base_sha, "-m", "PR117 fixture head"
            ).decode("ascii")
            merge_sha = fixture_git(
                "commit-tree", head_tree, "-p", base_sha, "-p", head_sha,
                "-m", "PR117 fixture merge",
            ).decode("ascii")
            fixture_git("update-ref", "refs/heads/dev", merge_sha)

            merge_parents = fixture_git("rev-list", "--parents", "-n", "1", merge_sha).decode("ascii").split()
            self.assertEqual(merge_parents[1:], [base_sha, head_sha])
            changed = fixture_git("diff", "--name-only", base_sha, head_sha).decode("utf-8").splitlines()
            self.assertEqual(set(changed), PR117_CHANGED_FILES)
            self.assertEqual(
                fixture_git("diff", "--name-only", head_sha, merge_sha), b""
            )

            push_manifest = self._run_classifier_fixture(
                event="push",
                payload={"before": base_sha, "after": merge_sha},
                target_sha=merge_sha,
                branch="dev",
                repo_root=fixture_repo,
            )
            pr_manifest = self._run_classifier_fixture(
                event="pull_request",
                payload={
                    "pull_request": {
                        "base": {"sha": base_sha},
                        "head": {"sha": head_sha},
                    }
                },
                target_sha=merge_sha,
                branch="classifier-push-parity",
                repo_root=fixture_repo,
            )

        for label, manifest in (("push", push_manifest), ("pull request", pr_manifest)):
            with self.subTest(event=label):
                self.assertEqual(set(manifest["files"]), PR117_CHANGED_FILES)
                self.assertEqual(manifest["class"], "full")
                self.assertFalse(manifest["fallback"])
                self.assertFalse(manifest["runtime_sensitive"])
                self.assertFalse(manifest["deployable"])
                self.assertEqual(manifest["reason"], CANDIDATE_PACKAGING_REASON)
                validate_manifest(manifest, expected_target_sha=merge_sha)

        # Auto-deploy consumes the generated artifact's authority bit.  This
        # exercises the same inline manifest contract that emits route_*
        # outputs for the no-op branch; the test never substitutes a literal
        # deployable=false input.
        route = self._run_auto_deploy_manifest_contract(push_manifest)
        self.assertEqual(route["route_class"], push_manifest["class"])
        self.assertEqual(route["route_deployable"], str(push_manifest["deployable"]).lower())
        self.assertEqual(route["route_recovery_bootstrap_only"], "false")
        self.assertEqual(route["route_fallback"], str(push_manifest["fallback"]).lower())
        self.assertEqual(route["route_digest"], push_manifest["digest"])
        auto = AUTO_DEPLOY_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn(
            'if [[ "$ROUTE_DEPLOYABLE" != "true"',
            auto,
        )
        self.assertIn(
            '"$ROUTE_RECOVERY_BOOTSTRAP_ONLY" == "true"',
            auto,
        )
        self.assertIn(
            'echo "deploy=false" >> "$GITHUB_OUTPUT"',
            auto,
        )

    def test_deployable_push_matrix_keeps_application_runtime_migration_and_release_paths(self) -> None:
        paths = (
            "platform/apps/platform_api/app/main.py",
            "platform/tools/platform_build_release.sh",
            "platform/alembic/versions/20260927_candidate.py",
        )
        for path in paths:
            with self.subTest(path=path):
                pull_request = classify(
                    [path],
                    event="pull_request",
                    target_sha=self.TARGET_SHA,
                    branch="feature/candidate",
                )
                push = classify(
                    [path],
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertEqual(pull_request["class"], "full")
                self.assertFalse(pull_request["deployable"])
                self.assertFalse(pull_request["fallback"])
                self.assertEqual(push["class"], "full")
                self.assertTrue(push["deployable"])
                self.assertFalse(push["fallback"])
                validate_manifest(push, expected_target_sha=self.TARGET_SHA, require_deployable=True)

        recovery_only = classify(
            [".github/workflows/platform-production-deploy.yml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(recovery_only["class"], "full")
        self.assertFalse(recovery_only["deployable"])
        self.assertFalse(recovery_only["fallback"])
        self.assertEqual(recovery_only["reason"], RECOVERY_BOOTSTRAP_REASON)
        validate_manifest(recovery_only, expected_target_sha=self.TARGET_SHA)

        retained_abort_paths = [
            ".github/workflows/platform-production-retained-load-abort.yml",
            "platform/tools/platform_abort_retained_load.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tests/test_platform_secret_artifact_boundary.py",
            "platform/tests/test_platform_evidence_privacy.py",
            "platform/tests/test_platform_workflow_provenance.py",
        ]
        self.assertTrue(
            set(retained_abort_paths)
            <= RECOVERY_BOOTSTRAP_FILES | RECOVERY_BOOTSTRAP_COMPANION_FILES
        )
        retained_abort_route = classify(
            retained_abort_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(retained_abort_route["class"], "full")
        self.assertEqual(retained_abort_route["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(retained_abort_route["deployable"])
        self.assertFalse(retained_abort_route["fallback"])
        retained_abort_no_op = classify_cumulative_baseline(
            retained_abort_route,
            retained_abort_paths,
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertTrue(retained_abort_no_op["no_op"])
        self.assertEqual(
            validate_cumulative_reconcile_route(retained_abort_no_op),
            {"no_op": True, "runtime_required": False},
        )
        with tempfile.TemporaryDirectory() as temporary:
            archive = self._write_production_classifier_archive(
                Path(temporary), retained_abort_route
            )
            accepted = validate_production_classifier_manifest(
                archive, target_sha=self.TARGET_SHA
            )
            self.assertEqual(accepted["reason"], RECOVERY_BOOTSTRAP_REASON)
            self.assertFalse(accepted["deployable"])

        hosted_ssr_diagnostic_paths = [
            "platform/tools/platform_ssr_capacity_diagnostic.py",
            "platform/tests/test_platform_cpu_profile.py",
            "platform/tools/platform_test_catalog.py",
            "platform/performance/README.md",
        ]
        self.assertTrue(set(hosted_ssr_diagnostic_paths) <= RECOVERY_BOOTSTRAP_FILES)
        hosted_ssr_diagnostic = classify(
            hosted_ssr_diagnostic_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(hosted_ssr_diagnostic["class"], "full")
        self.assertEqual(hosted_ssr_diagnostic["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(hosted_ssr_diagnostic["runtime_sensitive"])
        self.assertFalse(hosted_ssr_diagnostic["deployable"])
        self.assertFalse(hosted_ssr_diagnostic["fallback"])
        validate_manifest(hosted_ssr_diagnostic, expected_target_sha=self.TARGET_SHA)
        hosted_noop = classify_cumulative_baseline(
            hosted_ssr_diagnostic,
            hosted_ssr_diagnostic["files"],
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(hosted_noop),
            {"no_op": True, "runtime_required": False},
        )
        with tempfile.TemporaryDirectory() as temporary:
            archive = self._write_production_classifier_archive(
                Path(temporary), hosted_ssr_diagnostic
            )
            accepted = validate_production_classifier_manifest(
                archive, target_sha=self.TARGET_SHA,
            )
            self.assertEqual(accepted["reason"], RECOVERY_BOOTSTRAP_REASON)
            self.assertFalse(accepted["deployable"])

        for runtime_path, is_runtime_sensitive in (
            ("platform/apps/platform_api/app/main.py", False),
            ("platform/python_packages/platform_infra/config.py", True),
        ):
            with self.subTest(runtime_path=runtime_path):
                mixed = classify(
                    [*hosted_ssr_diagnostic_paths, runtime_path],
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertEqual(mixed["class"], "full")
                self.assertNotEqual(mixed["reason"], RECOVERY_BOOTSTRAP_REASON)
                self.assertEqual(mixed["runtime_sensitive"], is_runtime_sensitive)
                self.assertTrue(mixed["deployable"])
                self.assertFalse(mixed["fallback"])
                validate_manifest(
                    mixed,
                    expected_target_sha=self.TARGET_SHA,
                    require_deployable=True,
                )
                with self.assertRaisesRegex(
                    ProvenanceError,
                    "incremental manifest is not a full non-deployable source route",
                ):
                    classify_cumulative_baseline(
                        mixed, mixed["files"], expected_target_sha=self.TARGET_SHA,
                    )
                with tempfile.TemporaryDirectory() as temporary:
                    mixed_archive = self._write_production_classifier_archive(
                        Path(temporary), mixed
                    )
                    validated_mixed = validate_production_classifier_manifest(
                        mixed_archive,
                        target_sha=self.TARGET_SHA,
                    )
                    self.assertTrue(validated_mixed["deployable"])
                    self.assertEqual(
                        validated_mixed["runtime_sensitive"], is_runtime_sensitive,
                    )

        mixed = classify(
            [
                ".github/workflows/platform-host-tools-candidate.yml",
                "platform/apps/platform_api/app/main.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(mixed["class"], "full")
        self.assertTrue(mixed["deployable"])
        validate_manifest(mixed, expected_target_sha=self.TARGET_SHA, require_deployable=True)

        for application_path in (
            "platform/apps/platform_api/app/main.py",
            "platform/tools/platform_build_live_qa_runtime.py",
        ):
            with self.subTest(mixed_application_path=application_path):
                mixed_control = classify(
                    [
                        ".github/workflows/platform-production-autodeploy.yml",
                        ".github/workflows/platform-security.yml",
                        "platform/tests/test_platform_ci_classifier.py",
                        "platform/tools/platform_ci_classifier.py",
                        application_path,
                    ],
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertEqual(mixed_control["class"], "full")
                self.assertFalse(mixed_control["fallback"])
                self.assertTrue(mixed_control["deployable"])
                if application_path in RUNTIME_SENSITIVE_FILES:
                    self.assertTrue(mixed_control["runtime_sensitive"])
                validate_manifest(
                    mixed_control,
                    expected_target_sha=self.TARGET_SHA,
                    require_deployable=True,
                )

        for path in (
            "platform/alembic/env.py",
            "platform/alembic/versions/20260913_0053_tournament_list_read_model_retry.py",
            "platform/tools/platform_migration_scenario.py",
            "platform/tools/platform_migration_support.py",
            "platform/tools/platform_verify.py",
            "platform/tests/test_platform_verification_contract.py",
            ".github/workflows/platform-security.yml",
        ):
            with self.subTest(migration_route=path):
                manifest = classify(
                    [path],
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertEqual(manifest["class"], "full")
                self.assertEqual(tuple(manifest["expected_gates"]), FULL_GATE_IDS)
                self.assertFalse(manifest["fallback"])

        unknown_mixed = classify(
            [
                ".github/workflows/platform-security.yml",
                "platform/tools/platform_ci_classifier.py",
                "unknown-root-config.toml",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(unknown_mixed["class"], "full")
        self.assertTrue(unknown_mixed["fallback"])
        self.assertTrue(unknown_mixed["runtime_sensitive"])
        self.assertFalse(unknown_mixed["deployable"])
        validate_manifest(unknown_mixed, expected_target_sha=self.TARGET_SHA)

        for path, expected_class, expected_fallback, expected_gates in (
            (
                "platform/docs/deployment-runbook.md",
                "full",
                False,
                FULL_GATE_IDS,
            ),
            (
                "unknown-root-config.toml",
                "full",
                True,
                FULL_GATE_IDS,
            ),
        ):
            for event, branch in (
                ("pull_request", "feature/candidate"),
                ("push", "dev"),
            ):
                with self.subTest(path=path, event=event):
                    manifest = classify(
                        [path],
                        event=event,
                        target_sha=self.TARGET_SHA,
                        branch=branch,
                    )
                    self.assertEqual(manifest["class"], expected_class)
                    self.assertEqual(manifest["fallback"], expected_fallback)
                    self.assertEqual(manifest["expected_gates"], list(expected_gates))
                    self.assertFalse(manifest["deployable"])
                    validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)

    def test_release_runtime_sensitivity_is_exact_and_digest_bound(self) -> None:
        runtime_path = "platform/tools/platform_build_live_qa_runtime.py"
        settings_path = "platform/python_packages/platform_infra/config.py"
        self.assertIn(runtime_path, RUNTIME_SENSITIVE_FILES)
        self.assertIn(settings_path, RUNTIME_SENSITIVE_FILES)
        for path in (runtime_path, settings_path):
            with self.subTest(path=path):
                runtime = classify(
                    [path],
                    event="pull_request",
                    target_sha=self.TARGET_SHA,
                )
                self.assertTrue(runtime["runtime_sensitive"])
                validate_manifest(runtime, expected_target_sha=self.TARGET_SHA)

        for files in (
            ["platform/docs/test-suite-governance.md"],
            ["platform/apps/platform_web/package.json"],
        ):
            with self.subTest(files=files):
                manifest = classify(
                    files,
                    event="pull_request",
                    target_sha=self.TARGET_SHA,
                )
                self.assertFalse(manifest["runtime_sensitive"])
                validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)

        tampered = dict(runtime)
        tampered["runtime_sensitive"] = False
        tampered["digest"] = manifest_digest(tampered)
        with self.assertRaises(ClassifierError):
            validate_manifest(tampered)

    def test_project_guidance_companions_and_guide_only_route_are_dynamic(self) -> None:
        skill_paths = (
            ".agents/skills/code-cleanup-after-changes/SKILL.md",
            ".agents/skills/platform-code-change-verification/SKILL.md",
        )
        app_path = "platform/apps/platform_api/app/main.py"

        for companions in ((skill_paths[0],), (skill_paths[1],), skill_paths):
            with self.subTest(companions=companions):
                manifest = classify(
                    [app_path, *companions],
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertEqual(manifest["class"], "full")
                self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
                self.assertFalse(manifest["fallback"])
                self.assertFalse(manifest["runtime_sensitive"])
                self.assertTrue(manifest["deployable"])
                validate_manifest(
                    manifest,
                    expected_target_sha=self.TARGET_SHA,
                    require_deployable=True,
                )

        skill_only = classify(
            list(skill_paths),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(skill_only["class"], "full")
        self.assertEqual(skill_only["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(skill_only["reason"], PROJECT_GUIDANCE_REASON)
        self.assertFalse(skill_only["fallback"])
        self.assertFalse(skill_only["deployable"])

        docs_only = classify(
            ["platform/docs/CURRENT.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(docs_only["class"], "docs-only")
        self.assertEqual(docs_only["expected_gates"], list(DOCS_ONLY_GATE_IDS))
        self.assertFalse(docs_only["fallback"])
        self.assertFalse(docs_only["deployable"])

        for companion_paths in (
            skill_paths,
            (skill_paths[0],),
        ):
            docs_with_skills = classify(
                ["platform/docs/CURRENT.md", *companion_paths],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            self.assertEqual(docs_with_skills["class"], "full")
            self.assertEqual(docs_with_skills["expected_gates"], list(FULL_GATE_IDS))
            self.assertEqual(docs_with_skills["reason"], PROJECT_GUIDANCE_REASON)
            self.assertFalse(docs_with_skills["fallback"])
            self.assertFalse(docs_with_skills["deployable"])

        non_app_platform = classify(
            ["platform/tools/platform_verify.py", *skill_paths],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(non_app_platform["class"], "full")
        self.assertFalse(non_app_platform["fallback"])
        self.assertFalse(non_app_platform["deployable"])
        self.assertFalse(non_app_platform["runtime_sensitive"])

        unknown_agent = classify(
            [app_path, *skill_paths, ".agents/skills/unreviewed/SKILL.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(unknown_agent["class"], "full")
        self.assertEqual(unknown_agent["expected_gates"], list(FULL_GATE_IDS))
        self.assertTrue(unknown_agent["fallback"])
        self.assertFalse(unknown_agent["deployable"])

        unknown_root = classify(
            [app_path, *skill_paths, "unknown-root-config.toml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(unknown_root["class"], "full")
        self.assertTrue(unknown_root["fallback"])
        self.assertFalse(unknown_root["deployable"])

        for event, branch in (
            ("pull_request", "feature/skill-maintenance"),
            ("push", "feature/skill-maintenance"),
            ("workflow_dispatch", "dev"),
        ):
            with self.subTest(event=event, branch=branch):
                manifest = classify(
                    [app_path, *skill_paths],
                    event=event,
                    target_sha=self.TARGET_SHA,
                    branch=branch,
                )
                self.assertEqual(manifest["class"], "full")
                self.assertEqual(manifest["expected_gates"], list(FULL_GATE_IDS))
                self.assertFalse(manifest["fallback"])
                self.assertFalse(manifest["deployable"])
                validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)

    def test_out_of_scope_change_is_contract_only_and_never_deployable(self) -> None:
        manifest = classify(
            ["oldsparky_app/services/legacy.py", "README.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(manifest["class"], "out-of-scope")
        self.assertEqual(manifest["expected_gates"], list(OUT_OF_SCOPE_GATE_IDS))
        self.assertFalse(manifest["deployable"])
        self.assertFalse(manifest["fallback"])
        validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)

        guide_only = classify(
            ["AGENTS.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(guide_only["class"], "full")
        self.assertEqual(guide_only["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(guide_only["reason"], PROJECT_GUIDANCE_REASON)
        self.assertFalse(guide_only["fallback"])
        self.assertFalse(guide_only["deployable"])
        with tempfile.TemporaryDirectory() as temporary:
            guide_archive = self._write_production_classifier_archive(
                Path(temporary), guide_only
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    guide_archive,
                    target_sha=self.TARGET_SHA,
                    allow_project_guidance=True,
                ),
                guide_only,
            )

        api_with_guide = classify(
            ["AGENTS.md", "platform/python_packages/platform_infra/performance_diagnostic.py"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(api_with_guide["class"], "full")
        self.assertEqual(api_with_guide["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(api_with_guide["fallback"])
        self.assertFalse(api_with_guide["runtime_sensitive"])
        self.assertTrue(api_with_guide["deployable"])
        validate_manifest(api_with_guide, expected_target_sha=self.TARGET_SHA)
        with tempfile.TemporaryDirectory() as temporary:
            api_archive = self._write_production_classifier_archive(
                Path(temporary), api_with_guide
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    api_archive,
                    target_sha=self.TARGET_SHA,
                ),
                api_with_guide,
            )

        recovery_with_guide_paths = [
            "AGENTS.md",
            "platform/tools/platform_cpu_diagnostic_pair.py",
        ]
        recovery_with_guide = classify(
            recovery_with_guide_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        cumulative_recovery_with_guide = classify_cumulative_baseline_paths(
            recovery_with_guide_paths,
            target_sha=self.TARGET_SHA,
        )
        for recovery in (recovery_with_guide, cumulative_recovery_with_guide):
            self.assertEqual(recovery["class"], "full")
            self.assertEqual(recovery["expected_gates"], list(FULL_GATE_IDS))
            self.assertEqual(recovery["reason"], RECOVERY_BOOTSTRAP_REASON)
            self.assertFalse(recovery["fallback"])
            self.assertFalse(recovery["runtime_sensitive"])
            self.assertFalse(recovery["deployable"])
            validate_manifest(recovery, expected_target_sha=self.TARGET_SHA)
        with tempfile.TemporaryDirectory() as temporary:
            recovery_archive = self._write_production_classifier_archive(
                Path(temporary), recovery_with_guide
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    recovery_archive,
                    target_sha=self.TARGET_SHA,
                    require_reconcile_source=True,
                ),
                recovery_with_guide,
            )

    def test_unknown_global_dependency_and_merge_events_fail_closed(self) -> None:
        unknown = classify(
            ["new-root-build-config.toml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(unknown["class"], "full")
        self.assertTrue(unknown["fallback"])
        self.assertTrue(unknown["runtime_sensitive"])
        self.assertFalse(unknown["deployable"])
        with tempfile.TemporaryDirectory() as temporary:
            unknown_archive = self._write_production_classifier_archive(
                Path(temporary), unknown
            )
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    unknown_archive, target_sha=self.TARGET_SHA
                )

        merge_group = classify(
            ["platform/docs/CURRENT.md"],
            event="merge_group",
            target_sha=self.TARGET_SHA,
            branch="",
        )
        self.assertEqual(merge_group["class"], "full")
        self.assertTrue(merge_group["fallback"])
        self.assertTrue(merge_group["runtime_sensitive"])
        self.assertFalse(merge_group["deployable"])

        workflow_dispatch = classify(
            ["platform/docs/CURRENT.md"],
            event="workflow_dispatch",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(workflow_dispatch["event"], "workflow_dispatch")
        self.assertEqual(workflow_dispatch["class"], "docs-only")
        self.assertFalse(workflow_dispatch["fallback"])
        self.assertTrue(workflow_dispatch["runtime_sensitive"])
        self.assertFalse(workflow_dispatch["deployable"])

        shallow = classify(
            ["platform/docs/CURRENT.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
            repository_ready=False,
        )
        self.assertEqual(shallow["class"], "full")
        self.assertTrue(shallow["fallback"])
        self.assertTrue(shallow["runtime_sensitive"])
        self.assertFalse(shallow["deployable"])

    def test_malformed_input_cannot_be_promoted_by_tampering(self) -> None:
        malformed = classify(
            ["platform/docs/CURRENT.md", "../outside"],
            event="push",
            target_sha="not-a-sha",
            branch="dev",
        )
        self.assertEqual(malformed["class"], "full")
        self.assertTrue(malformed["fallback"])
        self.assertTrue(malformed["runtime_sensitive"])
        self.assertFalse(malformed["deployable"])
        validate_manifest(malformed)
        tampered = dict(malformed)
        tampered["expected_gates"] = list(DOCS_ONLY_GATE_IDS)
        with self.assertRaises(ClassifierError):
            validate_manifest(tampered)

    def test_security_workflow_is_always_routed_without_top_level_path_filters(self) -> None:
        workflow = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("merge_group:", workflow)
        self.assertNotRegex(workflow, re.compile(r"^\s{4}paths(?:-ignore)?:", re.MULTILINE))
        self.assertIn("platform_ci_classifier.py", workflow)
        self.assertIn("classifier-manifest.json", workflow)
        self.assertIn("if: ${{ always() }}", workflow)
        self.assertIn("platform-security-build", workflow)
        self.assertIn("expected_gates", workflow)
        self.assertIn("runtime_sensitive: ${{ steps.classify.outputs.runtime_sensitive }}", workflow)
        self.assertIn("release-runtime", workflow)
        self.assertIn("release-runtime-real", workflow)
        self.assertIn("name: Conditional release runtime fixture", workflow)
        self.assertIn("name: Trusted dev immutable release runtime", workflow)
        runtime_blocks = {}
        for job in ("release-runtime", "release-runtime-real"):
            match = re.search(
                rf"(?ms)^  {re.escape(job)}:\n(?P<block>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
                workflow,
            )
            self.assertIsNotNone(match)
            assert match is not None
            block = match.group("block")
            runtime_blocks[job] = block
            for required in (
                "github.event_name == 'push'",
                "github.ref == 'refs/heads/dev'",
            ):
                self.assertIn(required, block)
        self.assertIn("needs.classifier.outputs.class == 'full'", runtime_blocks["release-runtime"])
        self.assertIn("needs.classifier.outputs.deployable == 'true'", runtime_blocks["release-runtime"])
        self.assertIn("needs.classifier.outputs.runtime_sensitive == 'true'", runtime_blocks["release-runtime-real"])
        self.assertNotIn("outputs.deployable", runtime_blocks["release-runtime-real"])
        self.assertNotIn("schedule:", workflow)

    def test_cancel_safe_status_finalizer_overwrites_every_terminal_conclusion(self) -> None:
        workflow = STATUS_FINALIZER_WORKFLOW.read_text(encoding="utf-8")
        security = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        finalizer = yaml.safe_load(workflow)
        finalize_job = finalizer["jobs"]["finalize-status"]
        self.assertIn("workflow_run:", workflow)
        self.assertIn("workflows: [Platform security and build]", workflow)
        self.assertIn("types: [completed]", workflow)
        self.assertIn("always() &&", finalize_job["if"])
        self.assertIn("github.event_name != 'workflow_run'", finalize_job["if"])
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertNotIn("--location", workflow)
        self.assertIn("permissions:\n      actions: read\n      statuses: write", workflow)
        self.assertNotIn("actions/checkout", workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertIn("TARGET_SHA: ${{ github.event.workflow_run.head_sha }}", workflow)
        publish_step = next(
            step for step in finalize_job["steps"]
            if step.get("name") == "Publish exact completed run as terminal status"
        )
        self.assertEqual(
            publish_step["env"]["TARGET_SHA"],
            "${{ steps.status.outputs.target_sha }}",
        )
        self.assertIn("statuses/${TARGET_SHA}", publish_step["run"])
        failure_step = next(
            step for step in finalize_job["steps"]
            if step.get("name") == "Publish exact authenticated baseline finalizer failure"
        )
        self.assertEqual(
            failure_step["env"]["TARGET_SHA"],
            "${{ steps.status.outputs.failure_target_sha }}",
        )
        self.assertIn("failure() && steps.status.outputs.failure_context == 'platform-baseline-runtime'", failure_step["if"])
        for exact_binding in (
            'type(run.get("id")) is not int or run["id"] != int(run_id)',
            'type(run.get("run_attempt")) is not int or run["run_attempt"] != int(attempt)',
            'type(run.get("workflow_id")) is not int or run["workflow_id"] != int(workflow_id)',
            'run.get("head_sha") != target',
            'run.get("status") != "completed"',
            'run.get("conclusion") != "success"',
        ):
            self.assertIn(exact_binding, failure_step["run"])
        self.assertIn("attempt_url=", workflow)
        self.assertIn("SOURCE_RUN_URL", workflow)
        self.assertIn("/attempts/${SOURCE_RUN_ATTEMPT}", workflow)
        self.assertNotIn("commits/${TARGET_SHA}/statuses?per_page=100", workflow)
        self.assertNotIn("preserve_success", workflow)
        self.assertNotIn("updated_at", workflow)
        self.assertNotIn("status_rows", workflow)
        self.assertNotIn("pagination", workflow)
        self.assertIn('state = "success" if conclusion == "success" else "failure"', workflow)
        self.assertIn('"state": state', workflow)
        self.assertIn('"target_url": expected_base_url + "/attempts/" + attempt', workflow)
        self.assertIn('status_context = "platform-security-build"', workflow)
        self.assertIn('status_context = "platform-baseline-runtime"', workflow)
        self.assertIn('raise SystemExit("workflow-dispatch run mode is unavailable; no status will be published")', workflow)
        self.assertIn("SOURCE_RUN_URL: ${{ github.event.workflow_run.html_url }}", workflow)
        self.assertLess(
            workflow.index("name: Platform security status finalizer"),
            workflow.index("TARGET_SHA: ${{ github.event.workflow_run.head_sha }}"),
        )

        pending_at = security.index("--data", security.index("Mark platform security build pending"))
        first_gate_at = security.index("  backend-static:")
        final_at = security.index("  status-final:")
        self.assertLess(pending_at, first_gate_at)
        self.assertLess(first_gate_at, final_at)
        self.assertIn("needs: [classifier, baseline-runtime-guard, status-start", security)

    def _assert_baseline_parent_transition(self, script: str) -> None:
        target = self.TARGET_SHA
        repo = "StrayForest/old_sparky"
        api = "https://api.invalid"
        bot = {"id": 41898282, "login": "github-actions[bot]", "type": "Bot"}
        success = {"status": "completed", "conclusion": "success"}
        active = {"status": "in_progress", "conclusion": None}
        dispatch = "Dispatch exact-target baseline runtime proof"
        title = f"Platform production deploy mode=baseline-reconcile target={target} source=101.1 auto=102.1"
        urls = {"dev": "branches/dev", "security-statuses": f"commits/{target}/statuses?per_page=100&page=1"}
        status = {
            "id": 1, "creator": bot, "context": "platform-security-build",
            "created_at": "2021-01-01T00:00:00Z", "state": "success",
            "target_url": f"https://github.com/{repo}/actions/runs/101/attempts/1",
        }
        source_jobs = [
            {"name": name, **success} for name in (
                "CI route classifier", "status-start", "Exact-source host-tools pin preflight",
                "Web hermetic build", "Web hermetic core",
                "Web hermetic smoke (desktop-mobile)", "Web hermetic smoke (wide-tablet)",
                "Backend DB-free contours", "Backend PostgreSQL and Redis integration",
                "Backend privileged ephemeral contour (recovery-first)",
                "Backend privileged ephemeral contour (recovery-second)",
                "Backend privileged ephemeral contour (rollback-restore)",
                "Backend privileged ephemeral contour (remaining)", "Backend aggregate", "Python quality",
                "Security gates", "web-quality", "Web hermetic", "Documentation consistency",
                "Migration scenarios", "Verification contract", "status-final",
                "Conditional release runtime fixture", "Trusted dev immutable release runtime",
            )
        ] + [
            {"name": name, "status": "completed", "conclusion": "skipped"}
            for name in ("Authenticate internal baseline runtime proof", "Dispatch exact baseline proof finalizer")
        ]
        step = {"name": dispatch, "number": 2, **success}
        job = {"name": dispatch, "id": 431, "steps": [step], **success}
        auto_job = {
            "name": "Revalidate exact source and dispatch normal production child", **success,
            "steps": [{"name": "Dispatch production deployment or baseline reconciliation", **success}],
        }

        def jobs(*rows):
            return {"total_count": len(rows), "jobs": rows}

        fixtures = {
            "dev": {"name": "dev", "commit": {"sha": target}}, "security-statuses": [status],
            "security-jobs": jobs(*source_jobs), "autodeploy-jobs": jobs(auto_job), "deploy-jobs": jobs(job),
        }
        for key, run_id, workflow, name, event in (
            ("security", 101, "platform-security", "Platform security and build", "push"),
            ("autodeploy", 102, "platform-production-autodeploy", "Platform production auto-deploy", "workflow_run"),
            ("deploy", 103, "platform-production-deploy", "Platform production deploy", "workflow_dispatch"),
        ):
            path = f".github/workflows/{workflow}.yml"
            urls[f"{key}-workflow"] = f"actions/workflows/{workflow}.yml"
            urls[f"{key}-run"] = f"actions/runs/{run_id}"
            urls[f"{key}-jobs"] = f"actions/runs/{run_id}/attempts/1/jobs?per_page=100"
            fixtures[f"{key}-workflow"] = {"name": name, "path": path, "id": run_id + 100}
            fixtures[f"{key}-run"] = {
                "id": run_id, "workflow_id": run_id + 100, "run_attempt": 1, "event": event,
                "head_branch": "dev", "head_sha": target, "path": path, "repository": {"full_name": repo},
                **success,
            }
        parent = {**fixtures["deploy-run"], **active, "actor": bot, "name": title, "display_title": title}
        fixtures["deploy-run"] = parent
        queued = {**parent, "status": "queued"}
        # Exercise the actual no-checkout step. Only bounded GETs at the expected URLs are stubbed.
        stub = r"""
        declare -A reads=()
        sleep() { [[ "$*" == 5 ]]; }
        curl() {
          [[ "$1 $2 $3 $4 $5 $6 $7 $8 $9" == "--fail-with-body --silent --show-error --connect-timeout 5 --max-time 10 --max-filesize 4194304" ]]
          shift 9
          [[ "$#" == 9 && "$1 $3 $5 $8" == "--header --header --header --output" ]]
          local name="${9##*/}"
          name="${name%.json}"
          [[ "$7" == "$(<"$RUNNER_TEMP/$name.url")" ]]
          echo "$name" >> "$RUNNER_TEMP/calls"
          reads[$name]=$(( ${reads[$name]:-0} + 1 ))
          local reply="$RUNNER_TEMP/$name.${reads[$name]}"
          [[ -f "$reply" ]] || reply="$RUNNER_TEMP/$name"
          [[ -s "$reply" ]] || return 22
          cat "$reply" > "$9"
        }
        """
        env = {
            "GITHUB_REPOSITORY": repo, "GITHUB_SERVER_URL": "https://github.com", "GITHUB_API_URL": api,
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/dev", "TARGET_SHA": target,
            "GITHUB_SHA": target, "SOURCE_SECURITY_RUN_ID": "101", "SOURCE_SECURITY_RUN_ATTEMPT": "1",
            "AUTODEPLOY_RUN_ID": "102", "AUTODEPLOY_RUN_ATTEMPT": "1", "PRODUCTION_DEPLOY_RUN_ID": "103",
            "PRODUCTION_DEPLOY_RUN_ATTEMPT": "1", "PROOF_RUN_ID": "104", "PROOF_RUN_ATTEMPT": "1",
            "PATH": "/usr/bin:/bin", "GH_TOKEN": "fixture",
        }
        wait = {"deploy-run.1": queued}
        for case, overrides, ok, count in (
            ("ready", {}, True, 11),
            ("queued", wait, True, 24),
            ("dispatch and step pending", {"deploy-jobs.1": jobs({**job, **active, "steps": [{**step, **active}]})}, True, 24),
            ("dispatch pending", {"deploy-jobs.1": jobs({**job, **active})}, True, 24),
            ("queued forever", {"deploy-run": queued}, False, 59),
            ("terminal parent", {"deploy-run": {**parent, **success}}, False, 11),
            ("wrong actor", {"deploy-run": {**queued, "actor": {**bot, "id": 1}}}, False, 11),
            ("failed dispatch", {**wait, "deploy-jobs": jobs({**job, "conclusion": "failure"})}, False, 11),
            ("duplicate dispatch", {**wait, "deploy-jobs": jobs(job, job)}, False, 11),
            ("missing step", {**wait, "deploy-jobs": jobs({**job, "steps": []})}, False, 11),
            ("GET refused", {**wait, "deploy-run.2": None}, False, 12),
            ("different job", {**wait, "deploy-jobs.2": jobs({**job, "id": 432})}, False, 13),
            ("different attempt", {**wait, "deploy-run.2": {**parent, "run_attempt": 2}}, False, 13),
            ("queue regression", {**wait, "deploy-run.3": queued}, False, 24),
            ("superseded status", {**wait, "security-statuses.2": [{**status, "state": "pending"}]}, False, 24),
            ("new dev", {**wait, "dev.2": {"name": "dev", "commit": {"sha": "b" * 40}}}, False, 24),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for key, suffix in urls.items():
                    (root / f"{key}.url").write_text(f"{api}/repos/{repo}/{suffix}", encoding="utf-8")
                for key, reply in {**fixtures, **overrides}.items():
                    (root / key).write_text("" if reply is None else json.dumps(reply), encoding="utf-8")
                result = subprocess.run(
                    ["/bin/bash", "-c", stub + script], env={**env, "RUNNER_TEMP": tmp},
                    capture_output=True, text=True, timeout=15, check=False,
                )
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                self.assertEqual(result.stdout.count("Authenticated exact current dev"), int(ok))
                calls = (root / "calls").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(calls), count, result.stderr)
                if count == 24:
                    self.assertEqual(calls[11:13], ["deploy-run", "deploy-jobs"])
                    self.assertCountEqual(calls[-11:], urls)
                self.assertFalse(list(root.glob("platform-baseline-proof.*")))

    def test_internal_baseline_runtime_lane_is_closed_and_uses_a_distinct_status(self) -> None:
        workflow = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        self._assert_baseline_parent_transition(yaml.safe_load(workflow)["jobs"]["baseline-runtime-guard"]["steps"][0]["run"])
        production = PRODUCTION_WORKFLOW.read_text(encoding="utf-8")
        finalizer = STATUS_FINALIZER_WORKFLOW.read_text(encoding="utf-8")
        for input_name in (
            "proof_mode", "target_sha", "source_security_run_id",
            "source_security_run_attempt", "autodeploy_run_id",
            "autodeploy_run_attempt", "production_deploy_run_id",
            "production_deploy_run_attempt",
        ):
            self.assertIn(f"      {input_name}:", workflow)
        self.assertIn("default: standard", workflow)
        self.assertIn("          - baseline-runtime", workflow)
        self.assertIn("platform-baseline-runtime-v1:", workflow)
        self.assertNotIn("curl --fail-with-body --silent --show-error --location", workflow)
        self.assertIn("|| 'Platform security and build'", workflow)
        self.assertNotIn("platform-security-standard-v1", workflow)
        self.assertNotIn("platform-security-push-v1", workflow)
        self.assertIn('test "$TARGET_SHA" = "$GITHUB_SHA"', workflow)
        self.assertIn('test "$GITHUB_REF" = "refs/heads/dev"', workflow)
        self.assertIn('"baseline proof target is not the exact current dev head"', workflow)
        self.assertIn('"Platform production deploy mode=baseline-reconcile target={target} source={security_id}.{security_attempt} auto={auto_id}.{auto_attempt}"', workflow)
        self.assertIn('"Dispatch exact-target baseline runtime proof"', workflow)
        self.assertIn('parent.get("status") != "in_progress"', workflow)
        self.assertIn("contains(fromJSON(needs.classifier.outputs.expected_gates), 'backend')", workflow)
        self.assertIn('inputs.proof_mode == \'baseline-runtime\' && needs.baseline-runtime-guard.result == \'success\'', workflow)
        self.assertIn("Recheck exact current dev SHA immediately before runtime build", workflow)
        self.assertIn('"required_gates": [', workflow)
        self.assertIn('name: platform-baseline-runtime-receipt-${{ github.run_id }}-${{ github.run_attempt }}', workflow)
        self.assertIn('name: platform-baseline-runtime', workflow)
        self.assertIn('context=platform-baseline-runtime', workflow)
        self.assertIn('baseline-runtime) status_context=platform-baseline-runtime', workflow)
        self.assertIn('status_context = "platform-baseline-runtime"', finalizer)
        self.assertIn('expected_run_path = ".github/workflows/platform-security.yml"', finalizer)
        self.assertNotIn('platform-security.yml@', finalizer)
        self.assertIn('run.get("name") != display_title', finalizer)
        self.assertIn('run.get("name") != "Platform security and build"', finalizer)
        self.assertIn('display_title == "Platform security and build"', finalizer)
        self.assertIn("inputs.mode == 'baseline-reconcile'", production)
        self.assertIn("|| 'Platform production deploy'", production)
        self.assertIn('is_baseline_candidate = display_title.startswith("platform-baseline-runtime-v1:")', finalizer)
        self.assertIn('raise SystemExit("workflow-dispatch run mode is unavailable; no status will be published")', finalizer)
        finalizer_workflow = yaml.safe_load(finalizer)
        status_step = finalizer_workflow["jobs"]["finalize-status"]["steps"][0]
        status_blocks = _workflow_python_blocks(
            STATUS_FINALIZER_WORKFLOW,
            status_step["name"],
        )
        inventory_block = next(
            block for block in status_blocks if "required_success = {" in block
        )
        inventory_assignments = {
            target.id: ast.literal_eval(statement.value)
            for statement in ast.walk(ast.parse(inventory_block))
            if isinstance(statement, ast.Assign)
            for target in statement.targets
            if isinstance(target, ast.Name)
            and target.id in {"required_success", "required_skipped", "required_privileged_shards"}
        }
        self.assertEqual(
            inventory_assignments.get("required_success"),
            {
                "CI route classifier",
                "Authenticate internal baseline runtime proof",
                "Exact-source host-tools pin preflight",
                "Conditional release runtime fixture",
                "Trusted dev immutable release runtime",
                "status-start",
                "status-final",
                "Dispatch exact baseline proof finalizer",
            },
        )
        self.assertEqual(
            inventory_assignments.get("required_skipped"),
            {
                "Backend DB-free contours",
                "Backend PostgreSQL and Redis integration",
                "Backend aggregate",
                "Python quality",
                "Security gates",
                "web-quality",
                "Web hermetic",
                "Web hermetic build",
                "Web hermetic core",
                "Documentation consistency",
                "Migration scenarios",
                "Verification contract",
            },
        )
        self.assertEqual(
            inventory_assignments.get("required_privileged_shards"),
            {
                "Backend privileged ephemeral contour (recovery-first)",
                "Backend privileged ephemeral contour (recovery-second)",
                "Backend privileged ephemeral contour (rollback-restore)",
                "Backend privileged ephemeral contour (remaining)",
            },
        )
        self.assertIn(
            'skipped_privileged_matrix_job = "Backend privileged ephemeral contour (" + "$" + "{{ matrix.shard }})"',
            inventory_block,
        )
        self.assertNotIn("${{ matrix.shard }}", finalizer)
        self.assertIn("or any(expanded_shards.values())", inventory_block)
        self.assertIn("for name in required_success:", inventory_block)
        self.assertIn("for name in required_skipped:", inventory_block)
        self.assertIn('matches[0].get("status") != "completed"', inventory_block)
        self.assertIn('matches[0].get("conclusion") != "success"', inventory_block)
        self.assertIn('matches[0].get("conclusion") != "skipped"', inventory_block)
        self.assertIn('"success", "failure", "cancelled", "skipped", "timed_out"', finalizer)
        self.assertIn('if status_context == "platform-baseline-runtime" and conclusion == "success":', finalizer)
        self.assertNotIn('context = "platform-security-build"\n                  if is_baseline_candidate', finalizer)

    def test_baseline_proof_terminal_writer_is_success_only_and_separate_from_workflow_run(self) -> None:
        security = yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))
        finalizer = yaml.safe_load(STATUS_FINALIZER_WORKFLOW.read_text(encoding="utf-8"))
        security_jobs = security["jobs"]
        dispatch = security_jobs["dispatch-baseline-runtime-finalizer"]
        self.assertEqual(dispatch["permissions"], {"actions": "write"})
        self.assertEqual(dispatch["needs"], ["status-final"])
        self.assertIn("github.event_name == 'workflow_dispatch'", dispatch["if"])
        self.assertIn("inputs.proof_mode == 'baseline-runtime'", dispatch["if"])
        self.assertIn("needs.status-final.result == 'success'", dispatch["if"])
        dispatch_step = dispatch["steps"][0]
        self.assertEqual(dispatch_step["name"], "Dispatch the exact completed proof attempt to the terminal status finalizer")
        self.assertEqual(dispatch_step["env"]["PROOF_MODE"], "${{ inputs.proof_mode }}")
        self.assertEqual(dispatch_step["env"]["PROOF_RUN_ID"], "${{ github.run_id }}")
        self.assertEqual(dispatch_step["env"]["PROOF_RUN_ATTEMPT"], "${{ github.run_attempt }}")
        self.assertIn("test \"$GITHUB_REF\" = refs/heads/dev", dispatch_step["run"])
        self.assertIn("platform-security-status-finalizer.yml/dispatches", dispatch_step["run"])
        self.assertIn('"proof_run_id": run_id', dispatch_step["run"])
        self.assertIn('"proof_run_attempt": attempt', dispatch_step["run"])
        self.assertIn('"ref": "dev"', dispatch_step["run"])

        events = finalizer.get("on", finalizer.get(True, {}))
        self.assertEqual(events["workflow_run"]["types"], ["completed"])
        self.assertEqual(
            set(events["workflow_dispatch"]["inputs"]),
            {"proof_run_id", "proof_run_attempt"},
        )
        for input_spec in events["workflow_dispatch"]["inputs"].values():
            self.assertIs(input_spec["required"], True)
            self.assertEqual(input_spec["type"], "string")
        finalize_job = finalizer["jobs"]["finalize-status"]
        self.assertIn("startsWith(github.event.workflow_run.display_title, 'platform-baseline-runtime-v1:')", finalize_job["if"])
        self.assertIn("github.event.workflow_run.event == 'workflow_dispatch'", finalize_job["if"])
        self.assertEqual(
            finalize_job["concurrency"]["group"],
            "platform-status-finalizer-${{ github.event_name == 'workflow_run' && github.event.workflow_run.id || inputs.proof_run_id }}-${{ github.event_name == 'workflow_run' && github.event.workflow_run.run_attempt || inputs.proof_run_attempt }}",
        )
        self.assertEqual(finalize_job["permissions"], {"actions": "read", "statuses": "write"})
        validate_step = finalize_job["steps"][0]["run"]
        self.assertIn("deadline=$((SECONDS + 180))", validate_step)
        self.assertIn("while (( SECONDS < deadline ))", validate_step)
        self.assertIn('attempts/${SOURCE_RUN_ATTEMPT}', validate_step)
        self.assertIn('"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/runs/${SOURCE_RUN_ID}"', validate_step)
        self.assertIn('current.get("run_attempt") != int(attempt)', validate_step)
        self.assertIn('run.get("conclusion") != "success"', validate_step)
        publish_step = next(
            step for step in finalize_job["steps"]
            if step.get("name") == "Publish exact completed run as terminal status"
        )
        self.assertEqual(
            publish_step["env"]["TARGET_SHA"],
            "${{ steps.status.outputs.target_sha }}",
        )
        self.assertIn("${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/statuses/${TARGET_SHA}", publish_step["run"])

    def test_baseline_source_status_must_be_latest_for_the_exact_attempt(self) -> None:
        workflow = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        guard = workflow.split("  baseline-runtime-guard:", 1)[1].split(
            "  status-start:", 1
        )[0]
        script_match = re.search(
            r"(?ms)^\s+/usr/bin/python3 - .*?<<'PY'\n(?P<script>.*?)^\s+PY$",
            guard,
        )
        self.assertIsNotNone(script_match)
        assert script_match is not None
        guard_script = ast.parse(textwrap.dedent(script_match.group("script")))
        validator = next(
            node
            for node in guard_script.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "validate_source_security_status"
        )
        imports = [
            node
            for node in guard_script.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
        ]
        test_module = ast.Module(body=[*imports, validator], type_ignores=[])
        namespace: dict[str, object] = {}
        exec(compile(ast.fix_missing_locations(test_module), "baseline-status", "exec"), namespace)
        validate = namespace["validate_source_security_status"]

        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc).replace(microsecond=0)
        expected_url = "https://github.com/StrayForest/old_sparky/actions/runs/123/attempts/2"
        creator = {"login": "github-actions[bot]", "type": "Bot", "id": 41898282}
        source_status = {
            "id": 1,
            "context": "platform-security-build",
            "state": "success",
            "target_url": expected_url,
            "creator": creator,
            "created_at": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "updated_at": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        validate([source_status], expected_url)

        later_dispatch_status = {
            **source_status,
            "id": 2,
            "target_url": "https://github.com/StrayForest/old_sparky/actions/runs/456/attempts/1",
            "created_at": (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "updated_at": (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        with self.assertRaisesRegex(SystemExit, "superseded"):
            validate([later_dispatch_status, source_status], expected_url)

    def test_baseline_status_start_rejects_malformed_inputs_before_posting_pending(self) -> None:
        workflow = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        status_start = workflow.split("  status-start:", 1)[1].split(
            "  backend-static:", 1
        )[0]
        script_match = re.search(
            r"(?ms)^[ ]{8}run: \|\n(?P<script>.*)$",
            status_start,
        )
        self.assertIsNotNone(script_match)
        assert script_match is not None
        script = textwrap.dedent(script_match.group("script"))

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            fake_bin = temp_path / "bin"
            fake_bin.mkdir()
            marker = temp_path / "status-posted"
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                "#!/bin/sh\nprintf called > \"$STATUS_WRITE_MARKER\"\nexit 0\n",
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            base_environment = os.environ.copy()
            base_environment.update(
                {
                    "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    "STATUS_WRITE_MARKER": str(marker),
                    "EVENT_NAME": "workflow_dispatch",
                    "PROOF_MODE": "baseline-runtime",
                    "TESTED_SHA": "a" * 40,
                    "TARGET_SHA_INPUT": "a" * 40,
                    "GITHUB_REF": "refs/heads/dev",
                    "SOURCE_SECURITY_RUN_ID": "1001",
                    "SOURCE_SECURITY_RUN_ATTEMPT": "1",
                    "AUTODEPLOY_RUN_ID": "1002",
                    "AUTODEPLOY_RUN_ATTEMPT": "1",
                    "PRODUCTION_DEPLOY_RUN_ID": "1003",
                    "PRODUCTION_DEPLOY_RUN_ATTEMPT": "1",
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                    "GITHUB_RUN_ID": "1004",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_API_URL": "https://api.github.com",
                    "GH_TOKEN": "test-token",
                }
            )
            invalid_cases = (
                {"TARGET_SHA_INPUT": "b" * 40},
                {"SOURCE_SECURITY_RUN_ID": "0"},
                {"AUTODEPLOY_RUN_ATTEMPT": "01"},
                {"GITHUB_REF": "refs/heads/feature"},
            )
            for overrides in invalid_cases:
                with self.subTest(overrides=overrides):
                    marker.unlink(missing_ok=True)
                    environment = {**base_environment, **overrides}
                    result = subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", script],
                        check=False,
                        capture_output=True,
                        text=True,
                        env=environment,
                        timeout=5,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(marker.exists(), result.stdout + result.stderr)

    def test_baseline_status_final_requires_full_gates_and_both_runtime_proofs(self) -> None:
        workflow = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        status_final = workflow.split("  status-final:", 1)[1]
        script_match = re.search(
            r"(?ms)^\s+/usr/bin/python3 - <<'PY'\n(?P<script>.*?)^\s+PY$",
            status_final,
        )
        self.assertIsNotNone(script_match)
        assert script_match is not None
        status_script = textwrap.dedent(script_match.group("script"))
        expected_full = list(FULL_GATE_IDS)
        environment = os.environ.copy()
        environment.update(
            {
                "CLASSIFIER_RESULT": "success",
                "EVENT_NAME": "workflow_dispatch",
                "PROOF_MODE": "baseline-runtime",
                "BASELINE_GUARD_RESULT": "success",
                "HOST_TOOLS_PIN_PREFLIGHT_RESULT": "success",
                "TARGET_SHA_INPUT": self.TARGET_SHA,
                "PROOF_RUN_ID": "12345",
                "PROOF_RUN_ATTEMPT": "1",
                "ROUTE_EVENT": "workflow_dispatch",
                "ROUTE_CLASS": "docs-only",
                "ROUTE_DEPLOYABLE": "false",
                "ROUTE_FALLBACK": "false",
                "ROUTE_RUNTIME_SENSITIVE": "false",
                "ROUTE_TARGET_SHA": self.TARGET_SHA,
                "ROUTE_DIGEST": "b" * 64,
                "ROUTE_REASON": "trusted docs route",
                "EXPECTED_GATES": json.dumps(["docs", "verification-contract"]),
                "TESTED_SHA": self.TARGET_SHA,
                "STATUS_START_RESULT": "success",
                "WORKFLOW_REF": "refs/heads/dev",
                "BACKEND_RESULT": "success",
                "PYTHON_QUALITY_RESULT": "success",
                "SECURITY_RESULT": "success",
                "WEB_QUALITY_RESULT": "success",
                "WEB_HERMETIC_RESULT": "success",
                "DOCS_RESULT": "success",
                "MIGRATION_RESULT": "success",
                "VERIFICATION_CONTRACT_RESULT": "success",
                "RELEASE_RUNTIME_RESULT": "success",
                "RELEASE_RUNTIME_REAL_RESULT": "success",
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            summary_path = Path(directory) / "summary.json"
            environment["SUMMARY_PATH"] = str(summary_path)
            completed = subprocess.run(
                ["/usr/bin/python3"],
                input=status_script,
                text=True,
                capture_output=True,
                env=environment,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stdout.strip(), "true")
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["expected_gates"], expected_full)
            self.assertTrue(summary["requires_release_runtime"])
            self.assertTrue(summary["requires_real_release_runtime"])

            for missing_gate, gate in (
                ("release-runtime", "fixture"),
                ("release-runtime-real", "immutable"),
            ):
                with self.subTest(missing_gate=missing_gate):
                    failed_environment = dict(environment)
                    failed_environment[
                        "RELEASE_RUNTIME_RESULT"
                        if gate == "fixture"
                        else "RELEASE_RUNTIME_REAL_RESULT"
                    ] = "skipped"
                    failed_environment["SUMMARY_PATH"] = str(
                        Path(directory) / f"missing-{gate}.json"
                    )
                    failed = subprocess.run(
                        ["/usr/bin/python3"],
                        input=status_script,
                        text=True,
                        capture_output=True,
                        env=failed_environment,
                        check=False,
                    )
                    self.assertEqual(failed.returncode, 0, failed.stderr)
                    self.assertEqual(failed.stdout.strip(), "false")

            failed_preflight_environment = dict(environment)
            failed_preflight_environment["HOST_TOOLS_PIN_PREFLIGHT_RESULT"] = "failure"
            failed_preflight_environment["SUMMARY_PATH"] = str(
                Path(directory) / "failed-host-tools-preflight.json"
            )
            failed_preflight = subprocess.run(
                ["/usr/bin/python3"],
                input=status_script,
                text=True,
                capture_output=True,
                env=failed_preflight_environment,
                check=False,
            )
            self.assertEqual(failed_preflight.returncode, 0, failed_preflight.stderr)
            self.assertEqual(failed_preflight.stdout.strip(), "false")

            invalid_environment = dict(environment)
            invalid_environment["PROOF_MODE"] = "unrecognized"
            invalid_environment["SUMMARY_PATH"] = str(Path(directory) / "invalid.json")
            invalid = subprocess.run(
                ["/usr/bin/python3"],
                input=status_script,
                text=True,
                capture_output=True,
                env=invalid_environment,
                check=False,
            )
            self.assertEqual(invalid.returncode, 0, invalid.stderr)
            self.assertEqual(invalid.stdout.strip(), "false")

    def test_baseline_status_final_leaves_terminal_write_to_workflow_run_finalizer(self) -> None:
        workflow = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        status_final = workflow.split("  status-final:", 1)[1]
        script_match = re.search(
            r"(?ms)^[ ]{8}run: \|\n(?P<script>.*?)(?=^[ ]{6}- name:|\Z)",
            status_final,
        )
        self.assertIsNotNone(script_match)
        assert script_match is not None
        script = textwrap.dedent(script_match.group("script"))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            marker = root / "status-posted"
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$STATUS_WRITE_MARKER\"\n",
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            base_environment = os.environ.copy()
            base_environment.update(
                {
                    "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    "STATUS_WRITE_MARKER": str(marker),
                    "CLASSIFIER_RESULT": "success",
                    "EVENT_NAME": "workflow_dispatch",
                    "PROOF_MODE": "baseline-runtime",
                    "BASELINE_GUARD_RESULT": "success",
                    "HOST_TOOLS_PIN_PREFLIGHT_RESULT": "success",
                    "TARGET_SHA_INPUT": self.TARGET_SHA,
                    "PROOF_RUN_ID": "12345",
                    "PROOF_RUN_ATTEMPT": "1",
                    "ROUTE_EVENT": "workflow_dispatch",
                    "ROUTE_CLASS": "docs-only",
                    "ROUTE_DEPLOYABLE": "false",
                    "ROUTE_FALLBACK": "false",
                    "ROUTE_RUNTIME_SENSITIVE": "false",
                    "ROUTE_TARGET_SHA": self.TARGET_SHA,
                    "ROUTE_DIGEST": "b" * 64,
                    "ROUTE_REASON": "trusted docs route",
                    "EXPECTED_GATES": json.dumps(["docs", "verification-contract"]),
                    "TESTED_SHA": self.TARGET_SHA,
                    "STATUS_START_RESULT": "success",
                    "WORKFLOW_REF": "refs/heads/dev",
                    "BACKEND_RESULT": "success",
                    "PYTHON_QUALITY_RESULT": "success",
                    "SECURITY_RESULT": "success",
                    "WEB_QUALITY_RESULT": "success",
                    "WEB_HERMETIC_RESULT": "success",
                    "DOCS_RESULT": "success",
                    "MIGRATION_RESULT": "success",
                    "VERIFICATION_CONTRACT_RESULT": "success",
                    "RELEASE_RUNTIME_RESULT": "success",
                    "RELEASE_RUNTIME_REAL_RESULT": "success",
                    "SUMMARY_PATH": str(root / "summary.json"),
                    "GH_TOKEN": "test-token",
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                    "GITHUB_WORKSPACE": str(root),
                    "GITHUB_RUN_ID": "12345",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_API_URL": "https://api.github.com",
                }
            )
            baseline = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", script],
                check=False,
                capture_output=True,
                text=True,
                env=base_environment,
                timeout=10,
            )
            self.assertEqual(baseline.returncode, 0, baseline.stderr)
            self.assertFalse(marker.exists(), baseline.stdout + baseline.stderr)

            standard_environment = dict(base_environment)
            standard_environment.update(
                {
                    "PROOF_MODE": "standard",
                    "RELEASE_RUNTIME_RESULT": "skipped",
                    "RELEASE_RUNTIME_REAL_RESULT": "skipped",
                    "SUMMARY_PATH": str(root / "standard-summary.json"),
                }
            )
            standard = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", script],
                check=False,
                capture_output=True,
                text=True,
                env=standard_environment,
                timeout=10,
            )
            self.assertEqual(standard.returncode, 0, standard.stderr)
            self.assertTrue(marker.exists())
            self.assertEqual(marker.read_text(encoding="utf-8").count("\n"), 1)
            self.assertIn('"context": "platform-security-build"', marker.read_text(encoding="utf-8"))

    def test_successful_reduced_routes_keep_canonical_status_and_noop_autodeploy(self) -> None:
        security = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        auto = AUTO_DEPLOY_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('description="Platform security and build passed"', security)
        self.assertNotIn("Platform security passed; route=", security)
        self.assertNotIn("fail-closed fallback route", security)
        self.assertIn('"$ROUTE_DEPLOYABLE" != "true"', auto)
        self.assertIn('echo "deploy=false" >> "$GITHUB_OUTPUT"', auto)
        self.assertIn("Dispatch production deployment or baseline reconciliation", auto)
        self.assertIn("steps.gate.outputs.deploy == 'true'", auto)
        self.assertIn("platform_production_classifier_artifact.py manifest", auto)
        self.assertIn('"$ROUTE_CLASS" == "docs-only"', auto)

        for files in (
            ["platform/docs/deployment-runbook.md"],
            ["README.md"],
            ["unknown-root-config.toml"],
        ):
            with self.subTest(files=files):
                manifest = classify(
                    files,
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertFalse(manifest["deployable"])
                self.assertIn(manifest["class"], {"docs-only", "out-of-scope", "full"})
                status = {
                    "id": 9101,
                    "context": "platform-security-build",
                    "state": "success",
                    "description": "Platform security and build passed",
                    "target_url": "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/2",
                    "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "creator": {
                        "login": "github-actions[bot]",
                        "type": "Bot",
                        "id": 41898282,
                    },
                }
                validate_security_marker(
                    {
                        "id": 77,
                        "path": SECURITY_WORKFLOW_PATH,
                        "name": SECURITY_WORKFLOW_NAME,
                    },
                    {
                        "id": 1234,
                        "workflow_id": 77,
                        "name": SECURITY_WORKFLOW_NAME,
                        "path": SECURITY_WORKFLOW_PATH,
                        "run_attempt": 2,
                        "event": "push",
                        "head_branch": "dev",
                        "head_sha": self.TARGET_SHA,
                        "status": "completed",
                        "conclusion": "success",
                        "html_url": "https://github.com/StrayForest/old_sparky/actions/runs/1234",
                        "repository": {
                            "full_name": "StrayForest/old_sparky",
                            "name": "old_sparky",
                            "owner": {"login": "StrayForest"},
                        },
                    },
                    [status],
                    expected_run_id=1234,
                    expected_attempt=2,
                    expected_target_sha=self.TARGET_SHA,
                    expected_run_url="https://github.com/StrayForest/old_sparky/actions/runs/1234",
                )

    def test_autodeploy_reconciles_only_exact_full_nondeployable_families(self) -> None:
        auto = AUTO_DEPLOY_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("platform_production_classifier_artifact.py manifest", auto)
        self.assertIn("_is_recovery_bootstrap_only", auto)
        self.assertIn("_is_candidate_packaging_only", auto)
        self.assertIn("_is_storage_operations_only", auto)

        bootstrap_path = sorted(RECOVERY_BOOTSTRAP_FILES)[0]
        special_route = classify(
            [bootstrap_path],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(special_route["class"], "full")
        self.assertFalse(special_route["deployable"])
        self.assertFalse(special_route["fallback"])
        self.assertEqual(special_route["reason"], RECOVERY_BOOTSTRAP_REASON)
        special_outputs = self._run_auto_deploy_manifest_contract(special_route)
        self.assertEqual(special_outputs["route_class"], "full")
        self.assertEqual(special_outputs["route_deployable"], "false")
        self.assertEqual(special_outputs["route_recovery_bootstrap_only"], "true")
        self.assertEqual(special_outputs["route_candidate_packaging_only"], "false")
        self.assertEqual(special_outputs["route_docs_only"], "false")

        host_tools_adr = "platform/docs/adr/production-host-tools-provisioning.md"
        adr_push = classify(
            [host_tools_adr],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(adr_push["class"], "full")
        self.assertEqual(adr_push["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(adr_push["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(adr_push["fallback"])
        self.assertFalse(adr_push["runtime_sensitive"])
        self.assertFalse(adr_push["deployable"])
        adr_outputs = self._run_auto_deploy_manifest_contract(adr_push)
        self.assertEqual(adr_outputs["route_class"], "full")
        self.assertEqual(adr_outputs["route_deployable"], "false")
        self.assertEqual(adr_outputs["route_recovery_bootstrap_only"], "true")
        self.assertEqual(adr_outputs["route_candidate_packaging_only"], "false")
        self.assertEqual(adr_outputs["route_docs_only"], "false")

        release_runbook = "platform/docs/deployment-runbook.md"
        runbook_route = classify(
            [release_runbook],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(runbook_route["class"], "full")
        self.assertEqual(runbook_route["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(runbook_route["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(runbook_route["runtime_sensitive"])
        self.assertFalse(runbook_route["fallback"])
        self.assertFalse(runbook_route["deployable"])
        runbook_outputs = self._run_auto_deploy_manifest_contract(runbook_route)
        self.assertEqual(runbook_outputs["route_recovery_bootstrap_only"], "true")
        self.assertEqual(runbook_outputs["route_docs_only"], "false")

        adr_pr = classify(
            [host_tools_adr],
            event="pull_request",
            target_sha=self.TARGET_SHA,
            branch="feature",
        )
        self.assertEqual(adr_pr["class"], "full")
        self.assertEqual(adr_pr["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(adr_pr["fallback"])
        self.assertFalse(adr_pr["deployable"])

        overlap_route = classify(
            [".github/workflows/platform-production-autodeploy.yml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(overlap_route["reason"], RECOVERY_BOOTSTRAP_REASON)
        overlap_outputs = self._run_auto_deploy_manifest_contract(overlap_route)
        self.assertEqual(overlap_outputs["route_recovery_bootstrap_only"], "true")
        self.assertEqual(overlap_outputs["route_candidate_packaging_only"], "false")

        candidate_route = classify(
            sorted(CANDIDATE_PACKAGING_FILES),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(candidate_route["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(candidate_route["deployable"])
        self.assertFalse(candidate_route["runtime_sensitive"])
        candidate_outputs = self._run_auto_deploy_manifest_contract(candidate_route)
        self.assertEqual(candidate_outputs["route_recovery_bootstrap_only"], "false")
        self.assertEqual(candidate_outputs["route_candidate_packaging_only"], "true")
        self.assertEqual(candidate_outputs["route_docs_only"], "false")
        malformed_candidate = dict(candidate_route)
        malformed_candidate["runtime_sensitive"] = True
        malformed_candidate["digest"] = manifest_digest(malformed_candidate)
        self._run_auto_deploy_manifest_contract(malformed_candidate, expect_success=False)
        unknown_non_deployable = dict(candidate_route)
        unknown_non_deployable["reason"] = "unrecognized non-deployable reason"
        unknown_non_deployable["digest"] = manifest_digest(unknown_non_deployable)
        self._run_auto_deploy_manifest_contract(unknown_non_deployable, expect_success=False)

        docs_only = classify(
            ["platform/docs/CURRENT.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(docs_only["class"], "docs-only")
        self.assertEqual(docs_only["expected_gates"], list(DOCS_ONLY_GATE_IDS))
        self.assertFalse(docs_only["deployable"])
        docs_outputs = self._run_auto_deploy_manifest_contract(docs_only)
        self.assertEqual(docs_outputs["route_recovery_bootstrap_only"], "false")
        self.assertEqual(docs_outputs["route_candidate_packaging_only"], "false")
        self.assertEqual(docs_outputs["route_docs_only"], "true")
        self.assertIn('"$ROUTE_DOCS_ONLY" == "true"', auto)
        self.assertIn("--allow-docs-only", PRODUCTION_WORKFLOW.read_text(encoding="utf-8"))
        self.assertIn("--allow-candidate-packaging", auto)
        recovery_build = RECOVERY_BUILD_WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(recovery_build.count("--allow-candidate-packaging"), 1)
        route_validation = next(
            step["run"]
            for step in yaml.safe_load(recovery_build)["jobs"]["build"]["steps"]
            if step.get("name") == "Download and validate exact security route artifact"
        )
        self.assertIn("--allow-candidate-packaging", route_validation)
        bundle_step = next(
            step["run"]
            for step in yaml.safe_load(recovery_build)["jobs"]["build"]["steps"]
            if step.get("name") == "Build and validate deterministic recovery bundle"
        )
        self.assertNotIn("--allow-candidate-packaging", bundle_step)
        self.assertIn("env -u GH_TOKEN -u GITHUB_TOKEN /usr/bin/python3 -I -B", auto)

        self.assertIn("route_recovery_bootstrap_only", auto)
        self.assertIn("route_candidate_packaging_only", auto)
        self.assertIn(
            '"$ROUTE_CANDIDATE_PACKAGING_ONLY" == "true"',
            auto,
        )
        production = PRODUCTION_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("route_files_without_root_guide", production)
        self.assertEqual(
            production.count("manifest_args+=(--require-reconcile-source --allow-docs-only)"),
            1,
        )
        self.assertEqual(production.count("manifest_args+=(--require-reconcile-source)"), 1)
        self.assertIn("dispatch_mode=baseline-reconcile", auto)
        self.assertIn('case "$DISPATCH_MODE" in', auto)
        self.assertIn('mode": sys.argv[3]', auto)
        self.assertIn('autodeploy_run_id": sys.argv[4]', auto)
        self.assertIn('autodeploy_run_attempt": sys.argv[5]', auto)
        self.assertIn('AUTODEPLOY_RUN_ID: ${{ github.run_id }}', auto)
        self.assertIn('AUTODEPLOY_RUN_ATTEMPT: ${{ github.run_attempt }}', auto)
        self.assertIn('"ref": "dev"', auto)
        self.assertIn('"web_compression": "enabled"', auto)
        self.assertIn('"runtime_profile": "authenticated-read-admission-24x8"', auto)
        self.assertIn("platform_autodeploy_freshness_guard.py", auto)
        self.assertIn('--expected-sha "$TARGET_SHA"', auto)

    def test_live_qa_runtime_installer_change_is_deployable_and_runtime_sensitive(self) -> None:
        installer = "platform/tools/platform_live_qa_runtime_install.py"
        live_engine_preflight = (
            "platform/apps/platform_web/tests/support/live-engine-preflight.cjs"
        )
        live_qa_guard = "platform/tools/platform_live_qa_guard.py"
        live_qa_runtime_builder = "platform/tools/platform_build_live_qa_runtime.py"
        live_qa_guard_test = "platform/tests/test_platform_live_qa_guard.py"
        live_qa_wrapper_test = "platform/tests/test_platform_live_qa_wrappers.py"
        launch_helper = "platform/tools/platform_live_launch_trusted.sh"
        dispatcher = "platform/tools/platform_workflow_remote_dispatch.py"
        self.assertNotIn(installer, RECOVERY_BOOTSTRAP_FILES)
        self.assertNotIn(live_qa_guard, RECOVERY_BOOTSTRAP_FILES)
        self.assertNotIn(live_qa_runtime_builder, RECOVERY_BOOTSTRAP_FILES)
        self.assertNotIn(launch_helper, RECOVERY_BOOTSTRAP_FILES)
        self.assertNotIn(dispatcher, RECOVERY_BOOTSTRAP_FILES)
        self.assertIn(live_qa_guard, RUNTIME_SENSITIVE_FILES)
        self.assertIn(live_qa_runtime_builder, RUNTIME_SENSITIVE_FILES)
        self.assertIn(live_engine_preflight, RUNTIME_SENSITIVE_FILES)
        self.assertIn(launch_helper, RUNTIME_SENSITIVE_FILES)
        self.assertIn(dispatcher, RUNTIME_SENSITIVE_FILES)

        manifest = classify(
            [installer],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )

        self.assertEqual(manifest["class"], "full")
        self.assertTrue(manifest["deployable"])
        self.assertFalse(manifest["fallback"])
        self.assertTrue(manifest["runtime_sensitive"])

        runtime_test = "platform/tests/test_platform_live_qa_runtime_install.py"
        self.assertEqual(HOST_TOOLS_RUNTIME_TEST_FILES, {runtime_test})
        self.assertEqual(
            LIVE_QA_RUNTIME_PREFLIGHT_C_RANGE,
            {installer, runtime_test},
        )
        preflight_c_change = classify(
            [installer, runtime_test, "platform/docs/deployment-runbook.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(preflight_c_change["class"], "full")
        self.assertEqual(preflight_c_change["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(preflight_c_change["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(preflight_c_change["fallback"])
        self.assertFalse(preflight_c_change["deployable"])
        self.assertFalse(preflight_c_change["runtime_sensitive"])

        incomplete_preflight_c_change = classify(
            [installer, "platform/docs/deployment-runbook.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(incomplete_preflight_c_change["deployable"])
        self.assertTrue(incomplete_preflight_c_change["runtime_sensitive"])
        mixed_preflight_c_change = classify(
            [installer, runtime_test, live_qa_guard],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(mixed_preflight_c_change["deployable"])
        self.assertTrue(mixed_preflight_c_change["runtime_sensitive"])

        test_only_c_change = classify(
            [
                runtime_test,
                "platform/tests/test_platform_candidate_rollback_lifecycle.py",
                "platform/tests/test_platform_live_qa_wrappers.py",
                "platform/tests/test_platform_release_audit_hardening.py",
                "platform/tests/test_platform_release_build_contract.py",
                "platform/tests/test_platform_release_recovery_boundaries.py",
                "platform/tests/test_platform_release_venv_rollback.py",
                "platform/tests/test_platform_remote_workflow_guards.py",
                "platform/tools/platform_ci_classifier.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(test_only_c_change["class"], "full")
        self.assertEqual(test_only_c_change["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(test_only_c_change["fallback"])
        self.assertFalse(test_only_c_change["deployable"])
        self.assertFalse(test_only_c_change["runtime_sensitive"])

        installer_with_recovery_entrypoint = classify(
            [installer, "platform/tools/platform_recovery_bootstrap.py"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(installer_with_recovery_entrypoint["fallback"])
        self.assertFalse(installer_with_recovery_entrypoint["deployable"])
        self.assertFalse(installer_with_recovery_entrypoint["runtime_sensitive"])

        deploy_controller = "platform/tools/platform_release_deploy.sh"
        installer_with_deploy_controller = classify(
            [installer, deploy_controller],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(
            _is_host_tools_provisioning_only([installer, deploy_controller])
        )
        self.assertEqual(installer_with_deploy_controller["class"], "full")
        self.assertEqual(
            installer_with_deploy_controller["reason"], CANDIDATE_PACKAGING_REASON
        )
        self.assertFalse(installer_with_deploy_controller["fallback"])
        self.assertFalse(installer_with_deploy_controller["deployable"])
        self.assertFalse(installer_with_deploy_controller["runtime_sensitive"])

        rollback_controller = "platform/tools/platform_release_rollback.sh"
        installer_with_rollback_controller = classify(
            [installer, rollback_controller],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(
            _is_host_tools_provisioning_only([installer, rollback_controller])
        )
        self.assertFalse(installer_with_rollback_controller["fallback"])
        self.assertEqual(
            installer_with_rollback_controller["reason"], CANDIDATE_PACKAGING_REASON
        )
        self.assertFalse(installer_with_rollback_controller["deployable"])
        self.assertFalse(installer_with_rollback_controller["runtime_sensitive"])

        # Keep the original C18 source range literal: classifier/test/workflow
        # edits must not become the anchor that makes this range source-only.
        c18_source_paths = [
            "platform/docs/CURRENT.md",
            "platform/docs/release-state-machine.md",
            "platform/tests/test_platform_live_qa_runtime_install.py",
            "platform/tests/test_platform_release_recovery_boundaries.py",
            installer,
            rollback_controller,
        ]
        self.assertTrue(_is_host_tools_provisioning_only(c18_source_paths))
        self.assertTrue(_is_host_tools_c_bootstrap_only(c18_source_paths))
        self.assertFalse(_is_recovery_bootstrap_only(c18_source_paths))
        c18_route = classify(
            c18_source_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(c18_route["files"], sorted(c18_source_paths))
        self.assertEqual(c18_route["class"], "full")
        self.assertEqual(c18_route["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(c18_route["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(c18_route["fallback"])
        self.assertFalse(c18_route["deployable"])
        self.assertFalse(c18_route["runtime_sensitive"])
        validate_manifest(c18_route, expected_target_sha=self.TARGET_SHA)

        c18_actual_paths = [
            ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
            "platform/docs/CURRENT.md",
            "platform/docs/release-state-machine.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_host_tools_bundle.py",
            "platform/tests/test_platform_live_qa_runtime_install.py",
            "platform/tests/test_platform_release_recovery_boundaries.py",
            "platform/tools/platform_ci_classifier.py",
            installer,
            rollback_controller,
        ]
        self.assertTrue(_is_host_tools_provisioning_only(c18_actual_paths))
        self.assertTrue(_is_host_tools_c_bootstrap_only(c18_actual_paths))
        c18_actual_route = classify(
            c18_actual_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(c18_actual_route["files"], sorted(c18_actual_paths))
        self.assertEqual(c18_actual_route["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertEqual(c18_actual_route["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(c18_actual_route["fallback"])
        self.assertFalse(c18_actual_route["runtime_sensitive"])
        self.assertFalse(c18_actual_route["deployable"])
        validate_manifest(c18_actual_route, expected_target_sha=self.TARGET_SHA)

        # The complete reviewed C18 composition includes the exact recovery
        # publisher companion, the shared C2 source validator, and its owner
        # ADR. Keep every changed path literal so the test cannot pass through
        # edits to the classifier or workflow alone.
        c18_complete_source_paths = [
            ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
            "platform/docs/CURRENT.md",
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/docs/release-state-machine.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_host_tools_bundle.py",
            "platform/tests/test_platform_live_qa_runtime_install.py",
            "platform/tests/test_platform_release_recovery_boundaries.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_host_tools_pin.py",
            installer,
            rollback_controller,
        ]
        self.assertTrue(
            _is_host_tools_provisioning_only(c18_complete_source_paths)
        )
        self.assertTrue(_is_host_tools_c_bootstrap_only(c18_complete_source_paths))
        complete_c18_route = classify(
            c18_complete_source_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(
            complete_c18_route["files"], sorted(c18_complete_source_paths)
        )
        self.assertEqual(complete_c18_route["class"], "full")
        self.assertEqual(complete_c18_route["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(complete_c18_route["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(complete_c18_route["fallback"])
        self.assertFalse(complete_c18_route["runtime_sensitive"])
        self.assertFalse(complete_c18_route["deployable"])
        validate_manifest(complete_c18_route, expected_target_sha=self.TARGET_SHA)

        flat_alembic_c_source = [
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/docs/deployment-runbook.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_release_build_contract.py",
            "platform/tests/test_platform_validate_release_artifact.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_release_deploy.sh",
            "platform/tools/platform_run_alembic.sh",
            "platform/tools/platform_runtime_common.sh",
            "platform/tools/platform_test_catalog.py",
            "platform/tools/platform_validate_release_artifact.py",
        ]
        flat_alembic_c_route = classify(
            flat_alembic_c_source,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_host_tools_c_bootstrap_only(flat_alembic_c_source))
        self.assertEqual(flat_alembic_c_route["class"], "full")
        self.assertEqual(flat_alembic_c_route["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertEqual(flat_alembic_c_route["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(flat_alembic_c_route["runtime_sensitive"])
        self.assertFalse(flat_alembic_c_route["deployable"])
        published_c_followup_paths = [
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tools/platform_ci_classifier.py",
        ]
        published_c_followup_route = classify(
            published_c_followup_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_host_tools_c_bootstrap_only(published_c_followup_paths))
        self.assertEqual(published_c_followup_route["class"], "full")
        self.assertEqual(
            published_c_followup_route["reason"], CANDIDATE_PACKAGING_REASON
        )
        self.assertEqual(
            published_c_followup_route["expected_gates"], list(FULL_GATE_IDS)
        )
        self.assertFalse(published_c_followup_route["runtime_sensitive"])
        self.assertFalse(published_c_followup_route["deployable"])
        for helper in (
            "platform/tools/platform_run_alembic.sh",
            "platform/tools/platform_runtime_common.sh",
        ):
            with self.subTest(unpaired_helper=helper):
                unpaired_route = classify(
                    [helper],
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                self.assertFalse(_is_host_tools_c_bootstrap_only([helper]))
                self.assertTrue(unpaired_route["runtime_sensitive"])
                self.assertNotEqual(
                    unpaired_route["reason"], CANDIDATE_PACKAGING_REASON
                )
        with self.subTest(unrelated_controller_does_not_pair_runtime_common=True):
            unrelated_pair = [
                "platform/tools/platform_runtime_common.sh",
                "platform/tools/platform_recovery_bootstrap.py",
            ]
            self.assertFalse(_is_host_tools_c_bootstrap_only(unrelated_pair))

        for excluded_path in (
            ".github/workflows/platform-unreviewed-controller.yml",
            ".github/workflows/platform-production-deploy.yml",
            ".github/workflows/platform-host-tools-candidate.yml",
            "platform/contracts/host_tools_pin.json",
            ".github/workflows/platform-production-recovery-bootstrap-build.yml",
        ):
            with self.subTest(excluded_path=excluded_path):
                excluded_range = [installer, rollback_controller, excluded_path]
                self.assertFalse(
                    _is_host_tools_provisioning_only(excluded_range)
                )
                self.assertFalse(_is_host_tools_c_bootstrap_only(excluded_range))

        installer_with_app_change = classify(
            [
                installer,
                deploy_controller,
                "platform/tools/platform_live_qa_guard.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(installer_with_app_change["fallback"])
        self.assertTrue(installer_with_app_change["deployable"])
        self.assertTrue(installer_with_app_change["runtime_sensitive"])

        installer_rollback_with_app_change = classify(
            [installer, rollback_controller, live_qa_guard],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(installer_rollback_with_app_change["fallback"])
        self.assertTrue(installer_rollback_with_app_change["deployable"])
        self.assertTrue(installer_rollback_with_app_change["runtime_sensitive"])

        helper_manifest = classify(
            [live_engine_preflight],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(helper_manifest["class"], "full")
        self.assertEqual(helper_manifest["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(helper_manifest["fallback"])
        self.assertTrue(helper_manifest["runtime_sensitive"])
        self.assertTrue(helper_manifest["deployable"])

        helper_pr = classify(
            [live_engine_preflight],
            event="pull_request",
            target_sha=self.TARGET_SHA,
            branch=None,
        )
        self.assertEqual(helper_pr["class"], "full")
        self.assertEqual(helper_pr["expected_gates"], list(FULL_GATE_IDS))
        self.assertFalse(helper_pr["fallback"])
        self.assertTrue(helper_pr["runtime_sensitive"])
        self.assertFalse(helper_pr["deployable"])

        current_fix_paths = [
            live_qa_guard,
            live_qa_guard_test,
            live_qa_wrapper_test,
        ]
        for event, expected_deployable in (("push", True), ("pull_request", False)):
            current_fix = classify(
                current_fix_paths,
                event=event,
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            self.assertEqual(current_fix["class"], "full")
            self.assertFalse(current_fix["fallback"])
            self.assertTrue(current_fix["runtime_sensitive"])
            self.assertIs(current_fix["deployable"], expected_deployable)
            if event == "push":
                auto_route = self._run_auto_deploy_manifest_contract(current_fix)
                self.assertEqual(auto_route["route_deployable"], "true")
                self.assertEqual(auto_route["route_recovery_bootstrap_only"], "false")
                with tempfile.TemporaryDirectory() as temporary:
                    archive = self._write_production_classifier_archive(
                        Path(temporary), current_fix
                    )
                    trusted_route = validate_production_classifier_manifest(
                        archive,
                        target_sha=self.TARGET_SHA,
                        require_runtime_sensitive=True,
                    )
                self.assertEqual(trusted_route["files"], sorted(current_fix_paths))
                self.assertTrue(trusted_route["deployable"])

        helper_only = classify(
            [live_qa_guard],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(helper_only["deployable"])
        self.assertTrue(helper_only["runtime_sensitive"])
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                helper_only,
                [live_qa_guard],
                expected_target_sha=self.TARGET_SHA,
            )

        runtime_builder_only = classify(
            [live_qa_runtime_builder],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(runtime_builder_only["class"], "full")
        self.assertTrue(runtime_builder_only["deployable"])
        self.assertTrue(runtime_builder_only["runtime_sensitive"])
        with tempfile.TemporaryDirectory() as temporary:
            builder_archive = self._write_production_classifier_archive(
                Path(temporary), runtime_builder_only
            )
            trusted_builder = validate_production_classifier_manifest(
                builder_archive,
                target_sha=self.TARGET_SHA,
                require_runtime_sensitive=True,
            )
        self.assertEqual(trusted_builder["files"], [live_qa_runtime_builder])
        self.assertTrue(trusted_builder["deployable"])

        launch_helper_manifest = classify(
            [launch_helper],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(launch_helper_manifest["class"], "full")
        self.assertTrue(launch_helper_manifest["deployable"])
        self.assertFalse(launch_helper_manifest["fallback"])
        self.assertTrue(launch_helper_manifest["runtime_sensitive"])
        self.assertEqual(
            self._run_auto_deploy_manifest_contract(launch_helper_manifest)[
                "route_deployable"
            ],
            "true",
        )

        dispatcher_only = classify(
            [dispatcher],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(dispatcher_only["class"], "full")
        self.assertFalse(dispatcher_only["deployable"])
        self.assertFalse(dispatcher_only["runtime_sensitive"])
        self.assertEqual(dispatcher_only["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertEqual(
            self._run_auto_deploy_manifest_contract(dispatcher_only)[
                "route_recovery_bootstrap_only"
            ],
            "false",
        )

        dispatcher_and_pin = classify(
            [dispatcher, "platform/contracts/host_tools_pin.json"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(dispatcher_and_pin["class"], "full")
        self.assertTrue(dispatcher_and_pin["deployable"])
        self.assertTrue(dispatcher_and_pin["runtime_sensitive"])

        actual_current_to_candidate = [
            ".github/workflows/platform-production-autodeploy.yml",
            "platform/contracts/host_tools_pin.json",
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_host_tools_bundle.py",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tools/platform_test_catalog.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_production_classifier_artifact.py",
            dispatcher,
        ]
        current_to_candidate = classify(
            actual_current_to_candidate,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(current_to_candidate["class"], "full")
        self.assertTrue(current_to_candidate["deployable"])
        self.assertTrue(current_to_candidate["runtime_sensitive"])
        self.assertEqual(
            self._run_auto_deploy_manifest_contract(current_to_candidate)[
                "route_deployable"
            ],
            "true",
        )

        host_only = classify(
            [
                "platform/contracts/host_tools_pin.json",
                "platform/docs/adr/production-host-tools-provisioning.md",
                "platform/tests/test_platform_host_tools_bundle.py",
                "platform/tools/platform_test_catalog.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(host_only["class"], "full")
        self.assertFalse(host_only["deployable"])
        self.assertFalse(host_only["runtime_sensitive"])
        self.assertFalse(_is_host_tools_c_bootstrap_only(host_only["files"]))
        self.assertEqual(host_only["reason"], RECOVERY_BOOTSTRAP_REASON)
        host_only_route = classify_cumulative_baseline(
            host_only,
            host_only["files"],
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(host_only_route),
            {"no_op": True, "runtime_required": False},
        )

        # C12's exact source/test/doc subset pairs the bundled LiveQA helper
        # with its actual immutable controller. The source-only C bootstrap
        # validates the C2 pin and candidate closure independently instead
        # of running strict pin resolution against changed candidate source.
        c12_overlap = [
            "platform/docs/CURRENT.md",
            "platform/docs/deployment-runbook.md",
            "platform/docs/release-state-machine.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_candidate_rollback_lifecycle.py",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_live_qa_runtime_install.py",
            "platform/tests/test_platform_live_qa_wrappers.py",
            "platform/tests/test_platform_release_build_contract.py",
            "platform/tests/test_platform_release_recovery_boundaries.py",
            "platform/tools/platform_live_qa_runtime_install.py",
            "platform/tools/platform_release_deploy.sh",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_test_catalog.py",
        ]
        self.assertTrue(_is_host_tools_provisioning_only(c12_overlap))
        self.assertTrue(_is_host_tools_c_bootstrap_only(c12_overlap))
        self.assertFalse(_is_recovery_bootstrap_only(c12_overlap))
        c12_route = classify(
            c12_overlap,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(c12_route["class"], "full")
        self.assertEqual(c12_route["expected_gates"], list(FULL_GATE_IDS))
        self.assertEqual(c12_route["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(c12_route["runtime_sensitive"])
        self.assertFalse(c12_route["deployable"])
        self.assertFalse(c12_route["fallback"])
        c12_auto_route = self._run_auto_deploy_manifest_contract(c12_route)
        self.assertEqual(c12_auto_route["route_deployable"], "false")
        self.assertEqual(c12_auto_route["route_recovery_bootstrap_only"], "false")

        # Recovery-only changes outside the exact C host-tools family retain
        # the ordinary recovery-bootstrap route and strict resolver path.
        ordinary_recovery = classify(
            [".github/workflows/platform-production-recovery-bootstrap-build.yml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(_is_recovery_bootstrap_only(ordinary_recovery["files"]))
        self.assertFalse(_is_host_tools_provisioning_only(ordinary_recovery["files"]))
        self.assertFalse(_is_host_tools_c_bootstrap_only(ordinary_recovery["files"]))
        self.assertEqual(ordinary_recovery["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(ordinary_recovery["deployable"])
        self.assertFalse(ordinary_recovery["fallback"])
        ordinary_auto_route = self._run_auto_deploy_manifest_contract(ordinary_recovery)
        self.assertEqual(ordinary_auto_route["route_recovery_bootstrap_only"], "true")

        supervisor = "platform/tools/platform_production_deploy_supervisor.sh"
        self.assertNotIn(supervisor, RECOVERY_BOOTSTRAP_FILES)
        self.assertIn(supervisor, RUNTIME_SENSITIVE_FILES)

        # Exact M2 -> S host-tools/runtime change set that was previously
        # misclassified as recovery-bootstrap-only. Keep this path fixture
        # explicit so an allowlist edit cannot silently restore the no-op.
        m2_to_s_paths = [
            "platform/contracts/host_tools_pin.json",
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/docs/performance-transport-runbook.md",
            "platform/tests/test_platform_release_build_contract.py",
            supervisor,
        ]
        direct_m2_to_s = classify(
            m2_to_s_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(direct_m2_to_s["deployable"])
        self.assertTrue(direct_m2_to_s["runtime_sensitive"])
        self.assertEqual(
            self._run_auto_deploy_manifest_contract(direct_m2_to_s)[
                "route_deployable"
            ],
            "true",
        )

        # The classifier-only correction itself is a permitted bootstrap
        # increment. Reconciliation must still classify the complete active
        # M2 -> target range and notice the supervisor runtime change.
        classifier_fix_paths = [
            ".github/workflows/platform-production-autodeploy.yml",
            "platform/docs/deployment-runbook.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_production_classifier_artifact.py",
        ]
        incremental = classify(
            classifier_fix_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(incremental["deployable"])
        self.assertEqual(incremental["reason"], RECOVERY_BOOTSTRAP_REASON)

        cumulative = classify_cumulative_baseline(
            incremental,
            m2_to_s_paths + classifier_fix_paths + [live_qa_guard],
            expected_target_sha=self.TARGET_SHA,
        )
        decision = validate_cumulative_reconcile_route(cumulative)
        self.assertEqual(decision, {"no_op": False, "runtime_required": True})
        self.assertTrue(cumulative["manifest"]["deployable"])
        self.assertTrue(cumulative["manifest"]["runtime_sensitive"])
        self.assertFalse(cumulative["no_op"])

        incremental_auto = self._run_auto_deploy_manifest_contract(incremental)
        self.assertEqual(incremental_auto["route_recovery_bootstrap_only"], "true")
        deploy_auto = self._run_auto_deploy_manifest_contract(cumulative["manifest"])
        self.assertEqual(deploy_auto["route_deployable"], "true")
        self.assertEqual(deploy_auto["route_recovery_bootstrap_only"], "false")

        genuine_bootstrap = classify(
            [".github/workflows/platform-production-recovery-bootstrap-build.yml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertFalse(genuine_bootstrap["deployable"])
        self.assertTrue(_is_recovery_bootstrap_only(genuine_bootstrap["files"]))
        self.assertFalse(_is_host_tools_c_bootstrap_only(genuine_bootstrap["files"]))
        self.assertEqual(genuine_bootstrap["reason"], RECOVERY_BOOTSTRAP_REASON)
        bootstrap_route = classify_cumulative_baseline(
            genuine_bootstrap,
            genuine_bootstrap["files"],
            expected_target_sha=self.TARGET_SHA,
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(bootstrap_route),
            {"no_op": True, "runtime_required": False},
        )

    def test_service_recovery_source_and_secret_workflow_keep_full_runtime_route(self) -> None:
        paths = (
            ".github/workflows/platform-production-service-recovery.yml",
            "platform/tools/platform_api_worker_service_recovery.py",
            "platform/tests/test_platform_service_recovery_workflow.py",
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertIn(path, RUNTIME_SENSITIVE_FILES)
                manifest = classify(
                    [path], event="push", target_sha=self.TARGET_SHA, branch="dev"
                )
                self.assertEqual(manifest["class"], "full")
                self.assertFalse(manifest["fallback"])
                self.assertTrue(manifest["runtime_sensitive"])
                self.assertTrue(manifest["deployable"])
        for path in (
            "platform/tools/platform_ci_classifier.py",
            "platform/tests/test_platform_ci_classifier.py",
        ):
            # The recovery runtime paths are separately classified above;
            # these classifier paths retain their non-deployable bootstrap route.
            with self.subTest(classifier_path=path):
                self.assertNotIn(path, RUNTIME_SENSITIVE_FILES)
                classifier_change = classify(
                    [path], event="push", target_sha=self.TARGET_SHA, branch="dev"
                )
                self.assertEqual(classifier_change["class"], "full")
                self.assertFalse(classifier_change["fallback"])
                self.assertFalse(classifier_change["runtime_sensitive"])
                self.assertFalse(classifier_change["deployable"])
        combined = classify(
            [*paths, "platform/tools/platform_ci_classifier.py", "platform/tests/test_platform_ci_classifier.py"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(combined["class"], "full")
        self.assertFalse(combined["fallback"])
        self.assertTrue(combined["runtime_sensitive"])
        self.assertTrue(combined["deployable"])

    def test_deploy_consumers_validate_the_exact_classifier_artifact(self) -> None:
        auto = AUTO_DEPLOY_WORKFLOW.read_text(encoding="utf-8")
        production = PRODUCTION_WORKFLOW.read_text(encoding="utf-8")
        for workflow in (auto, production):
            self.assertIn("target_sha", workflow)
            self.assertIn("platform-ci-route", workflow)
            self.assertIn("digest", workflow)
        self.assertIn("runtime_sensitive", auto)
        classifier_tool = (
            REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"
        ).read_text(encoding="utf-8")
        self.assertIn("extract_single_manifest", classifier_tool)
        self.assertIn("runtime_sensitive", classifier_tool)
        self.assertIn("object_pairs_hook=_reject_duplicate_keys", classifier_tool)
        self.assertIn("type(manifest.get(\"deployable\")) is not bool", classifier_tool)
        self.assertIn("classifier_run_id", auto)
        self.assertIn("classifier_run_attempt", auto)
        self.assertIn("platform_production_classifier_artifact.py", production)
        self.assertIn("--allow-docs-only", production)

    def test_production_manifest_validator_runs_with_isolated_python(self) -> None:
        manifest = classify(
            sorted(RECOVERY_BOOTSTRAP_FILES),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        with tempfile.TemporaryDirectory() as temporary:
            archive = self._write_production_classifier_archive(
                Path(temporary), manifest
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(
                        REPO_ROOT
                        / "platform/tools/platform_production_classifier_artifact.py"
                    ),
                    "manifest",
                    str(archive),
                    "--target-sha",
                    self.TARGET_SHA,
                ],
                check=False,
                capture_output=True,
                text=True,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "classifier manifest accepted")

        recovery_with_storage_skill = [
            ".agents/skills/platform-storage-retention/SKILL.md",
            ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
            "platform/docs/CURRENT.md",
            "platform/docs/README.md",
            "platform/docs/adr/maintenance-failure-host-local-evidence.md",
            "platform/docs/adr/maintenance-failure-evidence-encryption.md",
            "platform/docs/adr/maintenance-failure-capture-and-reset.md",
            "platform/docs/adr/recovery-bootstrap-retained-abort.md",
            "platform/docs/deployment-runbook.md",
            "platform/docs/operations-runbook.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tools/platform_maintenance_failure_evidence.py",
            "platform/tools/platform_deploy_baseline.py",
            "platform/tools/platform_test_catalog.py",
        ]
        recovery_manifest = classify(
            recovery_with_storage_skill,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(recovery_manifest["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(recovery_manifest["fallback"])
        self.assertFalse(recovery_manifest["deployable"])
        self.assertTrue(
            _is_recovery_bootstrap_only(recovery_manifest["files"])
        )
        with tempfile.TemporaryDirectory() as temporary:
            recovery_archive = self._write_production_classifier_archive(
                Path(temporary), recovery_manifest
            )
            recovery_result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"),
                    "manifest",
                    str(recovery_archive),
                    "--target-sha",
                    self.TARGET_SHA,
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(recovery_result.returncode, 0, recovery_result.stderr)
        self.assertEqual(
            recovery_result.stdout.strip(), "classifier manifest accepted"
        )
        exact_idle_capture_paths = [
            "platform/docs/adr/maintenance-failure-host-local-evidence.md",
            "platform/docs/deployment-runbook.md",
            "platform/docs/operations-runbook.md",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tools/platform_maintenance_failure_evidence.py",
            "platform/tools/platform_host_tools_pin.py",
            "platform/tools/platform_test_catalog.py",
        ]
        exact_idle_capture = classify(
            exact_idle_capture_paths,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(exact_idle_capture["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(exact_idle_capture["runtime_sensitive"])
        self.assertFalse(exact_idle_capture["deployable"])
        self.assertFalse(exact_idle_capture["fallback"])
        with tempfile.TemporaryDirectory() as temporary:
            exact_archive = self._write_production_classifier_archive(
                Path(temporary), exact_idle_capture
            )
            exact_result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"),
                    "manifest",
                    str(exact_archive),
                    "--target-sha",
                    self.TARGET_SHA,
                    "--require-candidate-packaging",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(exact_result.returncode, 0, exact_result.stderr)
        self.assertEqual(exact_result.stdout.strip(), "classifier manifest accepted")
        recovery_build_workflow = (
            REPO_ROOT
            / ".github/workflows/platform-production-recovery-bootstrap-build.yml"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'else "recovery-bootstrap" if recovery_bootstrap_only',
            recovery_build_workflow,
        )
        recovery_route_validation = recovery_build_workflow.split(
            "recovery_bootstrap_only = (", 1
        )[1].split("project_guidance_only = (", 1)[0]
        self.assertIn(
            'and type(manifest.get("runtime_sensitive")) is bool',
            recovery_route_validation,
        )
        self.assertNotIn('manifest.get("runtime_sensitive") is True', recovery_route_validation)
        self.assertNotIn(
            "or recovery_bootstrap_only\n          route_family",
            recovery_build_workflow,
        )

        unknown_recovery = classify(
            [*recovery_with_storage_skill, "unknown-root-config.toml"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(unknown_recovery["fallback"])
        self.assertNotEqual(unknown_recovery["reason"], RECOVERY_BOOTSTRAP_REASON)
        with tempfile.TemporaryDirectory() as temporary:
            unknown_archive = self._write_production_classifier_archive(
                Path(temporary), unknown_recovery
            )
            unknown_result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"),
                    "manifest",
                    str(unknown_archive),
                    "--target-sha",
                    self.TARGET_SHA,
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertNotEqual(unknown_result.returncode, 0)
        self.assertIn("classifier validation rejected", unknown_result.stderr)

        runtime_manifest = classify(
            ["platform/apps/platform_api/app/main.py"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertTrue(runtime_manifest["deployable"])
        with tempfile.TemporaryDirectory() as temporary:
            runtime_archive = self._write_production_classifier_archive(
                Path(temporary), runtime_manifest
            )
            runtime_result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"),
                    "manifest",
                    str(runtime_archive),
                    "--target-sha",
                    self.TARGET_SHA,
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(runtime_result.returncode, 0, runtime_result.stderr)
        self.assertEqual(runtime_result.stdout.strip(), "classifier manifest accepted")

    def test_classifier_artifact_enumeration_covers_large_and_mutating_pages(self) -> None:
        auto = AUTO_DEPLOY_WORKFLOW.read_text(encoding="utf-8")
        production = PRODUCTION_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("?per_page=100&page=${page}", auto)
        self.assertIn("fetch_classifier_artifacts", auto)
        self.assertIn("total_count", auto)
        self.assertIn("contains duplicate IDs", auto)
        self.assertIn("pagination returned excess rows", auto)
        self.assertIn("pagination is incomplete", auto)
        self.assertIn("listing changed during validation", auto)
        self.assertIn("pagination exceeded its bound", auto)
        self.assertIn("<= 10_000", auto)
        self.assertIn("?per_page=100&page=${page}", production)
        self.assertIn("fetch_classifier_artifacts", production)
        classifier_tool = (
            REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"
        ).read_text(encoding="utf-8")
        self.assertIn("MAX_ARTIFACT_ROWS = 10_000", classifier_tool)
        self.assertIn("MAX_PAGES = 100", classifier_tool)
        self.assertIn("duplicate_keys", classifier_tool)
        self.assertIn("len(rows) != expected_total", classifier_tool)
        self._assert_classifier_artifact_attempt_metadata_accepts_only_absent_null_or_exact()

    def _assert_classifier_artifact_attempt_metadata_accepts_only_absent_null_or_exact(self) -> None:
        run_id = "123456"
        attempt = "2"
        expected_name = f"platform-ci-route-{run_id}-{attempt}"

        def write_snapshot(root: Path, run_attempt: object = ...) -> Path:
            workflow_run = {
                "id": int(run_id),
                "head_branch": "dev",
                "head_sha": self.TARGET_SHA,
            }
            if run_attempt is not ...:
                workflow_run["run_attempt"] = run_attempt
            pages = root / "pages"
            pages.mkdir(parents=True)
            page = pages / "page-1.json"
            page.write_text(
                json.dumps(
                    {
                        "total_count": 1,
                        "artifacts": [
                            {
                                "id": 987,
                                "name": expected_name,
                                "expired": False,
                                "workflow_run": workflow_run,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            page.chmod(0o600)
            return pages

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for metadata_value in (..., None, int(attempt)):
                first = write_snapshot(root / f"first-{metadata_value}", metadata_value)
                second = write_snapshot(root / f"second-{metadata_value}", metadata_value)
                self.assertEqual(
                    validate_production_classifier_metadata(
                        first,
                        second,
                        expected_name=expected_name,
                        run_id=run_id,
                        run_attempt=attempt,
                        target_sha=self.TARGET_SHA,
                    ),
                    987,
                )
            for invalid_attempt in (int(attempt) + 1, "2", False):
                first = write_snapshot(root / f"invalid-first-{invalid_attempt}", invalid_attempt)
                second = write_snapshot(root / f"invalid-second-{invalid_attempt}", invalid_attempt)
                with self.assertRaises(ClassifierArtifactError):
                    validate_production_classifier_metadata(
                        first,
                        second,
                        expected_name=expected_name,
                        run_id=run_id,
                        run_attempt=attempt,
                        target_sha=self.TARGET_SHA,
                    )

            auto_blocks = _workflow_python_blocks(
                AUTO_DEPLOY_WORKFLOW,
                "Download and validate exact classifier artifact",
            )
            selector = next(block for block in auto_blocks if "def identity(row):" in block)
            for artifact_attempt in (..., None, int(attempt)):
                first = root / f"auto-first-{artifact_attempt}.json"
                second = root / f"auto-second-{artifact_attempt}.json"
                artifact = {
                    "id": 987,
                    "name": expected_name,
                    "expired": False,
                    "workflow_run": {
                        "id": int(run_id),
                        "head_sha": self.TARGET_SHA,
                    },
                }
                if artifact_attempt is not ...:
                    artifact["workflow_run"]["run_attempt"] = artifact_attempt
                payload = json.dumps({"total_count": 1, "artifacts": [artifact]})
                first.write_text(payload, encoding="utf-8")
                second.write_text(payload, encoding="utf-8")
                selected = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-",
                        str(first),
                        str(second),
                        expected_name,
                        run_id,
                        attempt,
                        self.TARGET_SHA,
                    ],
                    input=selector,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                self.assertEqual(selected.returncode, 0, selected.stderr)
                self.assertEqual(selected.stdout.strip(), "987")
            wrong_attempt = dict(artifact)
            wrong_attempt["workflow_run"] = {**artifact["workflow_run"], "run_attempt": int(attempt) + 1}
            for bad_artifact in (
                wrong_attempt,
                {**artifact, "workflow_run": {**artifact["workflow_run"], "run_attempt": "2"}},
                {**artifact, "workflow_run": {**artifact["workflow_run"], "run_attempt": False}},
            ):
                payload = json.dumps({"total_count": 1, "artifacts": [bad_artifact]})
                first.write_text(payload, encoding="utf-8")
                second.write_text(payload, encoding="utf-8")
                rejected = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-",
                        str(first),
                        str(second),
                        expected_name,
                        run_id,
                        attempt,
                        self.TARGET_SHA,
                    ],
                    input=selector,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                self.assertNotEqual(rejected.returncode, 0)

    def test_production_manifest_reconcile_option_accepts_only_trusted_non_deployable_families(self) -> None:
        candidate = classify(
            sorted(CANDIDATE_PACKAGING_FILES),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(candidate["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(candidate["deployable"])
        self.assertFalse(candidate["runtime_sensitive"])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate_archive = self._write_production_classifier_archive(root, candidate)
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    candidate_archive, target_sha=self.TARGET_SHA
                )
            accepted_candidate = validate_production_classifier_manifest(
                candidate_archive,
                target_sha=self.TARGET_SHA,
                require_reconcile_source=True,
            )
            self.assertEqual(accepted_candidate["reason"], CANDIDATE_PACKAGING_REASON)
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    candidate_archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=True,
                )
            accepted_auto_candidate = validate_production_classifier_manifest(
                candidate_archive,
                target_sha=self.TARGET_SHA,
                allow_candidate_packaging=True,
            )
            self.assertEqual(
                accepted_auto_candidate["reason"], CANDIDATE_PACKAGING_REASON
            )
            accepted_candidate_skip = validate_production_classifier_manifest(
                candidate_archive,
                target_sha=self.TARGET_SHA,
                require_candidate_packaging=True,
            )
            self.assertEqual(
                accepted_candidate_skip["reason"], CANDIDATE_PACKAGING_REASON
            )
            host_tools = classify(
                sorted(HOST_TOOLS_PROVISIONING_FILES),
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            host_archive = self._write_production_classifier_archive(root, host_tools)
            accepted_host_tools = validate_production_classifier_manifest(
                host_archive,
                target_sha=self.TARGET_SHA,
                require_candidate_packaging=True,
            )
            self.assertEqual(accepted_host_tools["reason"], CANDIDATE_PACKAGING_REASON)
            self.assertFalse(accepted_host_tools["runtime_sensitive"])
            c18_companion_paths = [
                ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
                "platform/docs/CURRENT.md",
                "platform/docs/release-state-machine.md",
                "platform/docs/test-suite-governance.md",
                "platform/tests/test_platform_ci_classifier.py",
                "platform/tests/test_platform_host_tools_bundle.py",
                "platform/tests/test_platform_live_qa_runtime_install.py",
                "platform/tests/test_platform_release_recovery_boundaries.py",
                "platform/tools/platform_ci_classifier.py",
                "platform/tools/platform_live_qa_runtime_install.py",
                "platform/tools/platform_release_rollback.sh",
            ]
            c18_companion_manifest = classify(
                c18_companion_paths,
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            c18_companion_archive = self._write_production_classifier_archive(
                root, c18_companion_manifest
            )
            accepted_c18_companion = validate_production_classifier_manifest(
                c18_companion_archive,
                target_sha=self.TARGET_SHA,
                require_candidate_packaging=True,
            )
            self.assertEqual(accepted_c18_companion, c18_companion_manifest)
            candidate_skip_cli = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"),
                    "manifest",
                    str(candidate_archive),
                    "--target-sha",
                    self.TARGET_SHA,
                    "--require-candidate-packaging",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                candidate_skip_cli.returncode, 0, candidate_skip_cli.stderr
            )
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    candidate_archive,
                    target_sha=self.TARGET_SHA,
                    allow_candidate_packaging=True,
                    require_candidate_packaging=True,
                )
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    candidate_archive,
                    target_sha=self.TARGET_SHA,
                    allow_out_of_scope=True,
                    require_candidate_packaging=True,
                )
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    candidate_archive,
                    target_sha=self.TARGET_SHA,
                    require_recovery_bootstrap=True,
                )

            recovery_path = sorted(RECOVERY_BOOTSTRAP_FILES)[0]
            recovery = classify(
                [recovery_path],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            recovery_archive = self._write_production_classifier_archive(root, recovery)
            self.assertEqual(
                validate_production_classifier_manifest(
                    recovery_archive,
                    target_sha=self.TARGET_SHA,
                    require_reconcile_source=True,
                )["reason"],
                RECOVERY_BOOTSTRAP_REASON,
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    recovery_archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=True,
                    require_reconcile_source=True,
                )["reason"],
                RECOVERY_BOOTSTRAP_REASON,
            )
            validate_production_classifier_manifest(
                recovery_archive,
                target_sha=self.TARGET_SHA,
                require_recovery_bootstrap=True,
            )

            host_tools_adr = "platform/docs/adr/production-host-tools-provisioning.md"
            adr_route = classify(
                [host_tools_adr],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            adr_archive = self._write_production_classifier_archive(root, adr_route)
            accepted_adr = validate_production_classifier_manifest(
                adr_archive,
                target_sha=self.TARGET_SHA,
                require_recovery_bootstrap=True,
            )
            self.assertEqual(accepted_adr["reason"], RECOVERY_BOOTSTRAP_REASON)
            self.assertFalse(accepted_adr["deployable"])

            recovery_caller = "platform/tests/test_platform_recovery_workflow_caller.py"
            caller_route = classify(
                [recovery_caller],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            self.assertFalse(caller_route["deployable"])
            self.assertTrue(caller_route["runtime_sensitive"])
            caller_archive = self._write_production_classifier_archive(root, caller_route)
            caller_authority = validate_production_classifier_manifest(
                caller_archive,
                target_sha=self.TARGET_SHA,
                require_reconcile_source=True,
                require_runtime_sensitive=True,
            )
            self.assertEqual(caller_authority["files"], [recovery_caller])

            deployable = classify(
                ["platform/apps/platform_api/app/main.py"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            deployable_archive = self._write_production_classifier_archive(root, deployable)
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    deployable_archive,
                    target_sha=self.TARGET_SHA,
                    require_reconcile_source=True,
                )

    def test_security_run_provenance_accepts_only_the_exact_completed_run(self) -> None:
        workflow = {
            "id": 77,
            "path": SECURITY_WORKFLOW_PATH,
            "name": SECURITY_WORKFLOW_NAME,
        }
        run = {
            "id": 1234,
            "workflow_id": 77,
            "name": SECURITY_WORKFLOW_NAME,
            "path": SECURITY_WORKFLOW_PATH,
            "run_attempt": 2,
            "event": "push",
            "head_branch": "dev",
            "head_sha": self.TARGET_SHA,
            "status": "completed",
            "conclusion": "success",
            "html_url": "https://github.com/StrayForest/old_sparky/actions/runs/1234",
            "repository": {
                "full_name": "StrayForest/old_sparky",
                "name": "old_sparky",
                "owner": {"login": "StrayForest"},
            },
        }
        statuses = [
            {
                "id": 9100,
                "context": "platform-security-build",
                "state": "success",
                "description": "Platform security and build passed",
                "target_url": f"{run['html_url']}/attempts/{run['run_attempt']}",
                "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "creator": {
                    "login": "github-actions[bot]",
                    "type": "Bot",
                    "id": 41898282,
                },
            }
        ]
        validate_security_workflow_run(
            workflow,
            run,
            statuses,
            expected_run_id="1234",
            expected_run_attempt="2",
            expected_target_sha=self.TARGET_SHA,
        )
        validate_security_marker(
            workflow,
            run,
            statuses,
            expected_run_id=1234,
            expected_attempt=2,
            expected_target_sha=self.TARGET_SHA,
            expected_run_url=run["html_url"],
        )
        superseded_status = [dict(statuses[0])]
        superseded_status[0]["target_url"] = f"{run['html_url']}/attempts/3"
        with self.assertRaises(ProvenanceError):
            validate_security_marker(
                workflow,
                run,
                superseded_status,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.TARGET_SHA,
                expected_run_url=run["html_url"],
            )
        with self.assertRaises(ProvenanceError):
            validate_security_marker(
                workflow,
                run,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.TARGET_SHA,
                expected_run_url=f"{run['html_url']}/wrong",
            )
        invalid_statuses = []
        missing_creator = dict(statuses[0])
        missing_creator.pop("creator")
        invalid_statuses.append(("missing creator", missing_creator))
        for label, value in (
            ("null creator", None),
            (
                "wrong creator",
                {"login": "attacker", "type": "User", "id": 1},
            ),
            ("wrong context", "other-context"),
            ("wrong state", "failure"),
            (
                "wrong target URL",
                "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/1",
            ),
        ):
            candidate = dict(statuses[0])
            if "creator" in label:
                candidate["creator"] = value
            else:
                status_field = {
                    "wrong context": "context",
                    "wrong state": "state",
                    "wrong target URL": "target_url",
                }[label]
                candidate[status_field] = value
            invalid_statuses.append((label, candidate))
        for label, candidate in invalid_statuses:
            with self.subTest(status=label):
                with self.assertRaises(ClassifierError):
                    validate_security_workflow_run(
                        workflow,
                        run,
                        [candidate],
                        expected_run_id="1234",
                        expected_run_attempt="2",
                        expected_target_sha=self.TARGET_SHA,
                    )
        mismatches = {
            "run id": ("expected_run_id", "1235"),
            "run attempt": ("expected_run_attempt", "3"),
            "branch": ("run", {**run, "head_branch": "feature"}),
            "SHA": ("run", {**run, "head_sha": "b" * 40}),
            "event": ("run", {**run, "event": "workflow_dispatch"}),
            "conclusion": ("run", {**run, "conclusion": "failure"}),
        }
        for label, (kind, value) in mismatches.items():
            with self.subTest(mismatch=label):
                if kind == "expected_run_id":
                    kwargs = {
                        "expected_run_id": value,
                        "expected_run_attempt": "2",
                        "expected_target_sha": self.TARGET_SHA,
                    }
                    candidate_run = run
                elif kind == "expected_run_attempt":
                    kwargs = {
                        "expected_run_id": "1234",
                        "expected_run_attempt": value,
                        "expected_target_sha": self.TARGET_SHA,
                    }
                    candidate_run = run
                else:
                    kwargs = {
                        "expected_run_id": "1234",
                        "expected_run_attempt": "2",
                        "expected_target_sha": self.TARGET_SHA,
                    }
                    candidate_run = value
                with self.assertRaises(ClassifierError):
                    validate_security_workflow_run(
                        workflow,
                        candidate_run,
                        statuses,
                        **kwargs,
                    )
        for malformed_workflow, malformed_run, malformed_statuses in (
            (None, run, statuses),
            (workflow, None, statuses),
            (workflow, run, None),
            (workflow, run, [None]),
        ):
            with self.subTest(
                malformed=(malformed_workflow, malformed_run, malformed_statuses)
            ):
                with self.assertRaises(ClassifierError):
                    validate_security_workflow_run(
                        malformed_workflow,
                        malformed_run,
                        malformed_statuses,
                        expected_run_id="1234",
                        expected_run_attempt="2",
                        expected_target_sha=self.TARGET_SHA,
                    )

    def test_release_workflows_require_exact_run_metadata_and_status_binding(self) -> None:
        auto = AUTO_DEPLOY_WORKFLOW.read_text(encoding="utf-8")
        production = PRODUCTION_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("platform_workflow_provenance.py", auto)
        self.assertGreaterEqual(auto.count('"$PROVENANCE_TOOL" security'), 3)
        self.assertIn('"$PROVENANCE_TOOL" deployment', auto)
        self.assertNotIn("from datetime import", auto)
        self.assertNotIn("timestamp_re =", auto)
        self.assertNotIn("sorted(set(candidates)", auto)
        self.assertIn("statuses: read", auto)
        self.assertIn("?per_page=100&page=${page}", auto)
        self.assertIn("for snapshot in first second", auto)
        self.assertIn("if first != second:", auto)
        self.assertIn("/commits/${TARGET_SHA}/statuses?per_page=100&page=${page}", auto)
        self.assertIn("fetch_statuses", auto)
        self.assertIn("security status list response is malformed", auto)
        self.assertIn("status pagination response is malformed", auto)
        self.assertIn("status rows contain duplicate or malformed IDs", auto)
        self.assertIn("status pagination exceeded its bound", auto)
        self.assertNotIn("/commits/${TARGET_SHA}/status?per_page=100&page=${page}", auto)
        self.assertNotIn("/commits/${TARGET_SHA}/status\"", auto)
        self.assertNotIn("combined-status pagination", auto)
        self.assertIn("deployment run pagination exceeded its bound", auto)
        self.assertIn("deployment job pagination exceeded its bound", auto)
        self.assertIn("contains duplicate IDs", auto)
        self.assertIn("total_count changed during pagination", auto)
        self.assertIn("SECURITY_WORKFLOW_PATH: .github/workflows/platform-security.yml", auto)
        self.assertIn("SECURITY_WORKFLOW_FILE: platform-security.yml", auto)
        self.assertIn("actions/workflows/${SECURITY_WORKFLOW_FILE}", auto)
        self.assertIn("actions/workflows/platform-security.yml", production)
        for workflow, run_token in (
            (auto, "actions/runs/${SOURCE_RUN_ID}"),
            (production, "actions/runs/${CLASSIFIER_RUN_ID}"),
        ):
            self.assertIn(run_token, workflow)
            for field in (
                '"event": "push"',
                '"head_branch": "dev"',
                '"status": "completed"',
                '"conclusion": "success"',
                "run_attempt",
                "target_url",
            ):
                self.assertIn(field, workflow)
        self.assertIn("platform-security-build", auto)

    def test_status_final_is_fail_closed_for_published_statuses_and_routes(self) -> None:
        workflow = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        status_final = workflow.split("  status-final:", 1)[1]
        for event in ("pull_request", "push", "merge_group", "workflow_dispatch"):
            self.assertRegex(workflow, rf"(?m)^  {event}:", msg=f"missing {event} trigger")
        self.assertGreaterEqual(workflow.count("TESTED_SHA: ${{ github.sha }}"), 3)
        self.assertIn('--target-sha "$TESTED_SHA"', workflow)
        self.assertIn('source_head = (pull.get("head") or {}).get("sha")', workflow)
        self.assertIn(
            '["git", "diff", "--name-only", "-z", base, source_head, "--"]',
            workflow,
        )
        self.assertIn("route_target_sha != tested_sha", status_final)
        self.assertIn('"tested_sha": os.environ.get("TESTED_SHA", "")', status_final)
        self.assertIn('statuses/${TESTED_SHA}', workflow)
        self.assertNotIn('statuses/${GITHUB_SHA}', workflow)
        self.assertIn(
            'published_event = os.environ.get("EVENT_NAME") in {"push", "workflow_dispatch"}',
            status_final,
        )
        self.assertIn(
            'if [[ "$EVENT_NAME" == "push" || "$EVENT_NAME" == "workflow_dispatch" ]]; then',
            status_final,
        )
        self.assertIn("passed=$(", status_final)
        self.assertIn('if [[ "$passed" == "true" ]]; then', status_final)
        self.assertNotIn("GITHUB_ENV", status_final)
        self.assertNotIn("ROUTE_PASSED", status_final)

        # A pull request's source head can differ from the synthetic merge SHA
        # being tested; only the former belongs in the changed-file range.
        pr_source_head = "b" * 40
        self.assertNotEqual(pr_source_head, self.TARGET_SHA)
        pr_manifest = classify(
            ["platform/apps/platform_api/app/main.py"],
            event="pull_request",
            target_sha=self.TARGET_SHA,
        )
        self.assertEqual(pr_manifest["target_sha"], self.TARGET_SHA)
        self.assertEqual(pr_manifest["event"], "pull_request")
        self.assertIn("STATUS_START_RESULT", workflow)
        self.assertIn("published_event", workflow)
        self.assertIn("expected_by_class", workflow)
        self.assertIn("A full route can be CI-only", workflow)
        self.assertIn("ROUTE_EVENT", workflow)
        self.assertIn("classifier event does not match the workflow event", workflow)
        self.assertIn("classifier expected gates do not match its class", workflow)
        self.assertIn("classifier digest is missing", workflow)
        self.assertIn("status-start did not succeed before status publication", workflow)
        self.assertIn(
            'raw_runtime_sensitive = os.environ.get("ROUTE_RUNTIME_SENSITIVE", "")',
            status_final,
        )
        self.assertIn(
            'raw_runtime_sensitive not in {"true", "false"}',
            status_final,
        )
        self.assertIn(
            "classifier runtime-sensitive output is missing or malformed",
            status_final,
        )
        self.assertIn('deployable_full_dev_push = (', status_final)
        self.assertIn("or deployable_full_dev_push", status_final)
        self.assertIn("requires_real_release_runtime = baseline_mode or (", status_final)
        self.assertIn('release_runtime_result != "success"', status_final)
        self.assertIn('release_runtime_result != "skipped"', status_final)
        self.assertIn("RELEASE_RUNTIME_REAL_RESULT", status_final)
        self.assertIn("needs['release-runtime-real']", workflow)
        self.assertIn("requires_real_release_runtime", status_final)

        script_match = re.search(
            r"(?ms)^\s+/usr/bin/python3 - <<'PY'\n(?P<script>.*?)^\s+PY$",
            status_final,
        )
        self.assertIsNotNone(script_match)
        assert script_match is not None
        status_script = textwrap.dedent(script_match.group("script"))
        base_environment = {
            "CLASSIFIER_RESULT": "success",
            "PROOF_MODE": "standard",
            "BASELINE_GUARD_RESULT": "skipped",
            "HOST_TOOLS_PIN_PREFLIGHT_RESULT": "success",
            "EVENT_NAME": "pull_request",
            "ROUTE_EVENT": "pull_request",
            "ROUTE_CLASS": "docs-only",
            "ROUTE_DEPLOYABLE": "false",
            "ROUTE_FALLBACK": "false",
            "ROUTE_REASON": "trusted docs route",
            "ROUTE_DIGEST": "a" * 64,
            "ROUTE_TARGET_SHA": self.TARGET_SHA,
            "TESTED_SHA": self.TARGET_SHA,
            "EXPECTED_GATES": '["docs", "verification-contract"]',
            "DOCS_RESULT": "success",
            "VERIFICATION_CONTRACT_RESULT": "success",
            "STATUS_START_RESULT": "skipped",
            "WORKFLOW_REF": "refs/heads/feature",
            "RELEASE_RUNTIME_REAL_RESULT": "skipped",
        }
        status_cases = (
            ("missing", None, "false", "skipped", False),
            ("empty", "", "false", "skipped", False),
            ("uppercase", "TRUE", "false", "skipped", False),
            ("sensitive success", "true", "false", "success", True),
            ("sensitive skipped", "true", "false", "skipped", False),
            ("fallback success", "false", "true", "success", True),
            ("fallback skipped", "false", "true", "skipped", False),
            ("ordinary skipped", "false", "false", "skipped", True),
            ("ordinary success", "false", "false", "success", False),
        )
        with tempfile.TemporaryDirectory() as directory:
            for label, raw_runtime, raw_fallback, release_result, expected_passed in status_cases:
                with self.subTest(status_case=label):
                    environment = os.environ.copy()
                    environment.update(
                        {
                            **base_environment,
                            "ROUTE_FALLBACK": raw_fallback,
                            "RELEASE_RUNTIME_RESULT": release_result,
                            "SUMMARY_PATH": str(Path(directory) / f"{label}.json"),
                        }
                    )
                    if raw_runtime is not None:
                        environment["ROUTE_RUNTIME_SENSITIVE"] = raw_runtime
                    else:
                        environment.pop("ROUTE_RUNTIME_SENSITIVE", None)
                    completed = subprocess.run(
                        ["/usr/bin/python3"],
                        input=status_script,
                        text=True,
                        capture_output=True,
                        env=environment,
                        check=False,
                    )
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    self.assertEqual(completed.stdout.strip(), str(expected_passed).lower())
                    summary = json.loads(
                        Path(environment["SUMMARY_PATH"]).read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        summary["requires_release_runtime"],
                        raw_runtime == "true" or raw_fallback == "true",
                    )

            for preflight_result in (None, "failure", "skipped"):
                with self.subTest(host_tools_pin_preflight=preflight_result):
                    environment = os.environ.copy()
                    environment.update(base_environment)
                    if preflight_result is None:
                        environment.pop("HOST_TOOLS_PIN_PREFLIGHT_RESULT", None)
                    else:
                        environment["HOST_TOOLS_PIN_PREFLIGHT_RESULT"] = preflight_result
                    environment["SUMMARY_PATH"] = str(
                        Path(directory) / f"preflight-{preflight_result or 'missing'}.json"
                    )
                    completed = subprocess.run(
                        ["/usr/bin/python3"],
                        input=status_script,
                        text=True,
                        capture_output=True,
                        env=environment,
                        check=False,
                    )
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    self.assertEqual(completed.stdout.strip(), "false")

            web_pr_environment = {
                **base_environment,
                "ROUTE_CLASS": "web-pr-only",
                "ROUTE_REASON": "same-repository web-only PR",
                "EXPECTED_GATES": json.dumps(
                    [
                        "python-quality", "security", "docs", "web-quality",
                        "web-hermetic", "verification-contract",
                    ]
                ),
                "REPOSITORY": "StrayForest/old_sparky",
                "PR_BASE_REF": "dev",
                "PR_BASE_REPOSITORY": "StrayForest/old_sparky",
                "PR_HEAD_REPOSITORY": "StrayForest/old_sparky",
                "BACKEND_RESULT": "skipped",
                "MIGRATION_RESULT": "skipped",
                "PYTHON_QUALITY_RESULT": "success",
                "SECURITY_RESULT": "success",
                "WEB_QUALITY_RESULT": "success",
                "WEB_HERMETIC_RESULT": "success",
                "ROUTE_RUNTIME_SENSITIVE": "false",
                "RELEASE_RUNTIME_RESULT": "skipped",
                "RELEASE_RUNTIME_REAL_RESULT": "skipped",
            }
            environment = os.environ.copy()
            environment.update(web_pr_environment)
            environment["SUMMARY_PATH"] = str(Path(directory) / "web-pr.json")
            completed = subprocess.run(
                ["/usr/bin/python3"], input=status_script, text=True,
                capture_output=True, env=environment, check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stdout.strip(), "true")
            web_summary = json.loads(
                Path(environment["SUMMARY_PATH"]).read_text(encoding="utf-8")
            )
            self.assertEqual(
                web_summary["expected_gates"],
                json.loads(web_pr_environment["EXPECTED_GATES"]),
            )
            self.assertEqual(web_summary["requires_real_release_runtime"], False)

            environment["BACKEND_RESULT"] = "success"
            environment["SUMMARY_PATH"] = str(Path(directory) / "web-pr-backend-ran.json")
            completed = subprocess.run(
                ["/usr/bin/python3"], input=status_script, text=True,
                capture_output=True, env=environment, check=False,
            )
            self.assertEqual(completed.stdout.strip(), "false")

            trusted_base = {
                **base_environment,
                "EVENT_NAME": "push",
                "ROUTE_EVENT": "push",
                "ROUTE_CLASS": "full",
                "ROUTE_FALLBACK": "false",
                "ROUTE_RUNTIME_SENSITIVE": "true",
                "EXPECTED_GATES": json.dumps(
                    [
                        "backend",
                        "python-quality",
                        "security",
                        "migration",
                        "docs",
                        "web-quality",
                        "web-hermetic",
                        "verification-contract",
                    ]
                ),
                "BACKEND_RESULT": "success",
                "PYTHON_QUALITY_RESULT": "success",
                "SECURITY_RESULT": "success",
                "MIGRATION_RESULT": "success",
                "WEB_QUALITY_RESULT": "success",
                "WEB_HERMETIC_RESULT": "success",
                "STATUS_START_RESULT": "success",
                "RELEASE_RUNTIME_RESULT": "success",
            }
            trusted_cases = (
                (
                    "dev push real",
                    "push",
                    "refs/heads/dev",
                    "true",
                    "false",
                    "true",
                    "success",
                    "success",
                    True,
                    True,
                ),
                (
                    "dev push real skipped",
                    "push",
                    "refs/heads/dev",
                    "true",
                    "false",
                    "true",
                    "success",
                    "skipped",
                    False,
                    True,
                ),
                (
                    "dev push real failure",
                    "push",
                    "refs/heads/dev",
                    "true",
                    "false",
                    "true",
                    "success",
                    "failure",
                    False,
                    True,
                ),
                (
                    "dev manual real",
                    "workflow_dispatch",
                    "refs/heads/dev",
                    "true",
                    "false",
                    "false",
                    "success",
                    "success",
                    True,
                    True,
                ),
                (
                    "fallback dev real",
                    "push",
                    "refs/heads/dev",
                    "true",
                    "true",
                    "false",
                    "success",
                    "success",
                    True,
                    True,
                ),
                (
                    "ordinary dev both skipped",
                    "push",
                    "refs/heads/dev",
                    "false",
                    "false",
                    "false",
                    "skipped",
                    "skipped",
                    True,
                    False,
                ),
                # Candidate packaging keeps the full gate class but is a
                # successful CI-only push when deployable=false.
                (
                    "candidate packaging dev no-op",
                    "push",
                    "refs/heads/dev",
                    "false",
                    "false",
                    "false",
                    "skipped",
                    "skipped",
                    True,
                    False,
                ),
                (
                    "deployable dev push real builder skipped",
                    "push",
                    "refs/heads/dev",
                    "false",
                    "false",
                    "true",
                    "success",
                    "skipped",
                    True,
                    False,
                ),
                (
                    "deployable dev push fixture missing",
                    "push",
                    "refs/heads/dev",
                    "false",
                    "false",
                    "true",
                    "missing",
                    "skipped",
                    False,
                    False,
                ),
                (
                    "deployable dev push fixture success",
                    "push",
                    "refs/heads/dev",
                    "false",
                    "false",
                    "true",
                    "success",
                    "skipped",
                    True,
                    False,
                ),
                (
                    "non-dev manual fixture only",
                    "workflow_dispatch",
                    "refs/heads/feature",
                    "true",
                    "false",
                    "false",
                    "success",
                    "skipped",
                    True,
                    False,
                ),
                (
                    "merge group fixture only",
                    "merge_group",
                    "refs/heads/gh-readonly-queue/main/pr-1-abc",
                    "true",
                    "false",
                    "false",
                    "success",
                    "skipped",
                    True,
                    False,
                ),
            )
            for (
                label,
                event_name,
                workflow_ref,
                raw_runtime_sensitive,
                raw_fallback,
                raw_deployable,
                fixture_result,
                real_result,
                expected_passed,
                expected_requires_real,
            ) in trusted_cases:
                with self.subTest(trusted_status_case=label):
                    environment = os.environ.copy()
                    environment.update(
                        {
                            **trusted_base,
                            "EVENT_NAME": event_name,
                            "ROUTE_EVENT": event_name,
                            "WORKFLOW_REF": workflow_ref,
                            "ROUTE_RUNTIME_SENSITIVE": raw_runtime_sensitive,
                            "ROUTE_FALLBACK": raw_fallback,
                            "ROUTE_DEPLOYABLE": raw_deployable,
                            "RELEASE_RUNTIME_RESULT": fixture_result,
                            "RELEASE_RUNTIME_REAL_RESULT": real_result,
                            "SUMMARY_PATH": str(Path(directory) / f"trusted-{label}.json"),
                        }
                    )
                    completed = subprocess.run(
                        ["/usr/bin/python3"],
                        input=status_script,
                        text=True,
                        capture_output=True,
                        env=environment,
                        check=False,
                    )
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    self.assertEqual(completed.stdout.strip(), str(expected_passed).lower())
                    summary = json.loads(
                        Path(environment["SUMMARY_PATH"]).read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        summary["requires_real_release_runtime"], expected_requires_real
                    )

    def test_manifest_is_json_serializable_for_artifact_transport(self) -> None:
        manifest = classify(
            ["platform/apps/platform_web/package.json"],
            event="pull_request",
            target_sha=self.TARGET_SHA,
        )
        encoded = json.dumps(manifest, sort_keys=True)
        self.assertEqual(json.loads(encoded), manifest)

    def test_github_output_rejects_newline_and_control_in_reason(self) -> None:
        manifest = classify(
            ["platform/apps/platform_web/package.json"],
            event="pull_request",
            target_sha=self.TARGET_SHA,
        )
        manifest["reason"] = "safe\nmalicious=true"
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ClassifierError):
                _write_github_output(Path(temporary) / "output", manifest)

    def test_github_output_is_bounded_single_line(self) -> None:
        manifest = classify(
            ["platform/apps/platform_web/package.json"],
            event="pull_request",
            target_sha=self.TARGET_SHA,
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            _write_github_output(output, manifest)
            raw = output.read_text(encoding="utf-8")
            self.assertTrue(raw.endswith("\n"))
            for line in raw.splitlines():
                self.assertNotIn("\r", line)
                self.assertNotIn("\n", line)
                self.assertLessEqual(len(line), 520)

    def test_classifier_zip_rejects_traversal_symlink_bomb_and_duplicate(self) -> None:
        payload = b'{"schema":1}\n'

        def assert_rejected(entries: list[tuple[zipfile.ZipInfo | str, bytes]]) -> None:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                archive = root / "artifact.zip"
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as handle:
                        for name, value in entries:
                            handle.writestr(name, value)
                with self.assertRaises(UnsafeZipError):
                    extract_single_manifest(archive, root / "unpacked")

        assert_rejected([("../classifier-manifest.json", payload)])
        symlink = zipfile.ZipInfo("classifier-manifest.json")
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        assert_rejected([(symlink, b"target")])
        assert_rejected([("classifier-manifest.json", b"0" * 200_000)])
        assert_rejected(
            [
                ("classifier-manifest.json", payload),
                ("classifier-manifest.json", payload),
            ]
        )

    def test_classifier_zip_extracts_only_regular_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "artifact.zip"
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as handle:
                handle.writestr("classifier-manifest.json", b'{"schema":1}\n')
            manifest = extract_single_manifest(archive, root / "unpacked")
            self.assertEqual(manifest.name, "classifier-manifest.json")
            self.assertEqual(manifest.read_bytes(), b'{"schema":1}\n')
            metadata = manifest.stat()
            self.assertEqual(metadata.st_nlink, 1)
            self.assertEqual(metadata.st_mode & 0o777, 0o600)

    def test_classifier_zip_rejects_ratio_special_and_existing_destination(self) -> None:
        payload = b"0" * 256_000
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "artifact.zip"
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as handle:
                handle.writestr("classifier-manifest.json", payload)
            with self.assertRaises(UnsafeZipError):
                extract_single_manifest(archive, root / "unpacked")

            special_archive = root / "special.zip"
            special = zipfile.ZipInfo("classifier-manifest.json")
            special.external_attr = (stat.S_IFCHR | 0o600) << 16
            with zipfile.ZipFile(special_archive, "w", compression=zipfile.ZIP_STORED) as handle:
                handle.writestr(special, b"{}")
            with self.assertRaises(UnsafeZipError):
                extract_single_manifest(special_archive, root / "special-out")

            existing = root / "existing"
            existing.mkdir()
            with zipfile.ZipFile(root / "valid.zip", "w", compression=zipfile.ZIP_STORED) as handle:
                handle.writestr("classifier-manifest.json", b"{}")
            with self.assertRaises(UnsafeZipError):
                extract_single_manifest(root / "valid.zip", existing)

    def test_production_artifact_validator_accepts_only_exact_docs_only_mode(self) -> None:
        files = ["platform/docs/operations-runbook.md"]
        manifest = classify(
            files,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(manifest["class"], "docs-only")
        self.assertEqual(manifest["reason"], DOCS_ONLY_REASON)
        self.assertEqual(manifest["expected_gates"], list(DOCS_ONLY_GATE_IDS))
        self.assertIs(manifest["runtime_sensitive"], False)
        self.assertIs(manifest["deployable"], False)
        self.assertIs(manifest["fallback"], False)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = self._write_production_classifier_archive(root, manifest)
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    archive, target_sha=self.TARGET_SHA
                )
            exact = validate_production_classifier_manifest(
                archive,
                target_sha=self.TARGET_SHA,
                require_docs_only=True,
            )
            self.assertEqual(exact, manifest)
            self.assertEqual(
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=True,
                ),
                manifest,
            )
            docs_with_guide = classify(
                [*files, "AGENTS.md"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            docs_with_guide_root = root / "with-guide"
            docs_with_guide_root.mkdir()
            docs_with_guide_archive = self._write_production_classifier_archive(
                docs_with_guide_root, docs_with_guide
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    docs_with_guide_archive,
                    target_sha=self.TARGET_SHA,
                    require_docs_only=True,
                ),
                docs_with_guide,
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=True,
                    require_reconcile_source=True,
                ),
                manifest,
            )
            cli = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"),
                    "manifest",
                    str(archive),
                    "--target-sha",
                    self.TARGET_SHA,
                    "--require-docs-only",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)

            malformed_docs = [
                dict(manifest, reason="full verification required"),
                dict(manifest, expected_gates=list(FULL_GATE_IDS)),
                dict(manifest, runtime_sensitive=True),
                dict(manifest, deployable=True),
                dict(manifest, fallback=True),
                dict(manifest, target_sha="b" * 40),
            ]
            malformed_docs.extend(
                [
                    dict(manifest, files=["platform/docs/../tools/runtime.py"]),
                    dict(manifest, files=["platform/docs/.."]),
                    dict(manifest, files=["platform/docs/."]),
                    dict(manifest, files=["platform/docs/a/.."]),
                    dict(manifest, files=["platform/docs\\runtime.md"]),
                    dict(manifest, files=["platform/docs/a.md", "platform/docs/a.md"]),
                ]
            )
            for changed in malformed_docs:
                changed["digest"] = manifest_digest(changed)
                changed_archive = self._write_production_classifier_archive(
                    root, changed
                )
                with self.subTest(changed=changed):
                    with self.assertRaises(ClassifierArtifactError):
                        validate_production_classifier_manifest(
                            changed_archive,
                            target_sha=self.TARGET_SHA,
                            require_docs_only=True,
                        )
                    with self.assertRaises(ClassifierArtifactError):
                        validate_production_classifier_manifest(
                            changed_archive,
                            target_sha=self.TARGET_SHA,
                            allow_docs_only=True,
                        )

            mixed = classify(
                ["platform/docs/operations-runbook.md", "platform/tools/runtime.py"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            mixed_archive = self._write_production_classifier_archive(root, mixed)
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    mixed_archive,
                    target_sha=self.TARGET_SHA,
                    require_docs_only=True,
                )
            # The producer's allow mode permits normal full routes; its caller
            # must still branch on the validated class before deciding to skip.
            self.assertEqual(
                validate_production_classifier_manifest(
                    mixed_archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=True,
                )["class"],
                "full",
            )
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    mixed_archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=True,
                    require_reconcile_source=True,
                )

            unknown = dict(manifest, **{"class": "unknown"})
            unknown["digest"] = manifest_digest(unknown)
            unknown_archive = self._write_production_classifier_archive(root, unknown)
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    unknown_archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=True,
                )

            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=True,
                    require_docs_only=True,
                )
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=1,
                )

    def test_storage_operations_classifier_and_artifact_route_are_exact(self) -> None:
        files = sorted(
            STORAGE_OPERATIONS_FILES | {"platform/docs/CURRENT.md"}
        )
        manifest = classify(
            files,
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(manifest["class"], "full")
        self.assertEqual(tuple(manifest["expected_gates"]), FULL_GATE_IDS)
        self.assertTrue(manifest["runtime_sensitive"])
        self.assertFalse(manifest["deployable"])
        self.assertFalse(manifest["fallback"])
        self.assertEqual(manifest["reason"], STORAGE_OPERATIONS_REASON)
        validate_manifest(manifest, expected_target_sha=self.TARGET_SHA)

        skill_only = classify(
            [".agents/skills/platform-storage-retention/SKILL.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(skill_only["reason"], STORAGE_OPERATIONS_REASON)
        self.assertEqual(tuple(skill_only["expected_gates"]), FULL_GATE_IDS)
        self.assertTrue(skill_only["runtime_sensitive"])
        self.assertFalse(skill_only["deployable"])
        self.assertFalse(skill_only["fallback"])

        skill_with_application = classify(
            [
                ".agents/skills/platform-storage-retention/SKILL.md",
                "platform/apps/platform_api/app/main.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertNotEqual(skill_with_application["reason"], STORAGE_OPERATIONS_REASON)
        self.assertTrue(skill_with_application["deployable"])
        self.assertFalse(skill_with_application["fallback"])

        skill_with_unknown = classify(
            [
                ".agents/skills/platform-storage-retention/SKILL.md",
                "unknown-root-config.toml",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertNotEqual(skill_with_unknown["reason"], STORAGE_OPERATIONS_REASON)
        self.assertTrue(skill_with_unknown["fallback"])
        self.assertFalse(skill_with_unknown["deployable"])

        unrelated_mixed = classify(
            [
                ".github/workflows/platform-production-storage-diagnostics.yml",
                "platform/tools/unreviewed_storage_helper.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertNotEqual(unrelated_mixed["reason"], STORAGE_OPERATIONS_REASON)
        self.assertTrue(unrelated_mixed["deployable"])
        self.assertFalse(unrelated_mixed["fallback"])
        self.assertTrue(unrelated_mixed["runtime_sensitive"])

        global_mixed = classify(
            [
                ".github/workflows/platform-production-storage-diagnostics.yml",
                "unknown-root-config.toml",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertNotEqual(global_mixed["reason"], STORAGE_OPERATIONS_REASON)
        self.assertTrue(global_mixed["fallback"])
        self.assertFalse(global_mixed["deployable"])

        shared_controls_only = classify(
            [
                ".github/workflows/platform-production-autodeploy.yml",
                "platform/tests/test_platform_ci_classifier.py",
                "platform/tools/platform_ci_classifier.py",
                "platform/tools/platform_production_classifier_artifact.py",
                "platform/tools/platform_test_catalog.py",
            ],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        self.assertEqual(shared_controls_only["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(shared_controls_only["deployable"])
        self.assertFalse(shared_controls_only["fallback"])

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = self._write_production_classifier_archive(root, manifest)
            accepted = validate_production_classifier_manifest(
                archive, target_sha=self.TARGET_SHA
            )
            self.assertEqual(accepted["reason"], STORAGE_OPERATIONS_REASON)
            self.assertEqual(
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    allow_docs_only=True,
                )["reason"],
                STORAGE_OPERATIONS_REASON,
            )
            with self.assertRaises(ClassifierArtifactError):
                validate_production_classifier_manifest(
                    archive,
                    target_sha=self.TARGET_SHA,
                    require_reconcile_source=True,
                )

            storage_with_guide = classify(
                [*files, "AGENTS.md"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            self.assertEqual(storage_with_guide["reason"], STORAGE_OPERATIONS_REASON)
            self.assertTrue(storage_with_guide["runtime_sensitive"])
            self.assertFalse(storage_with_guide["deployable"])
            storage_with_guide_archive = self._write_production_classifier_archive(
                root, storage_with_guide
            )
            self.assertEqual(
                validate_production_classifier_manifest(
                    storage_with_guide_archive,
                    target_sha=self.TARGET_SHA,
                ),
                storage_with_guide,
            )

            inconsistent = dict(manifest)
            inconsistent["runtime_sensitive"] = False
            inconsistent["digest"] = manifest_digest(inconsistent)
            with self.assertRaises(ClassifierError):
                validate_manifest(inconsistent, expected_target_sha=self.TARGET_SHA)

            out_of_scope = classify(
                ["README.md", "tools/maintenance.py"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            self.assertEqual(out_of_scope["class"], "out-of-scope")
            self.assertEqual(out_of_scope["expected_gates"], list(OUT_OF_SCOPE_GATE_IDS))
            self.assertFalse(out_of_scope["runtime_sensitive"])
            self.assertFalse(out_of_scope["deployable"])
            self.assertFalse(out_of_scope["fallback"])
            out_of_scope_archive = self._write_production_classifier_archive(
                root, out_of_scope
            )
            for options in ({}, {"allow_docs_only": True}, {"allow_candidate_packaging": True}):
                with self.subTest(out_of_scope_options=options):
                    with self.assertRaises(ClassifierArtifactError):
                        validate_production_classifier_manifest(
                            out_of_scope_archive,
                            target_sha=self.TARGET_SHA,
                            **options,
                        )
            accepted_out_of_scope = validate_production_classifier_manifest(
                out_of_scope_archive,
                target_sha=self.TARGET_SHA,
                allow_out_of_scope=True,
            )
            self.assertEqual(accepted_out_of_scope["digest"], out_of_scope["digest"])
            self.assertEqual(
                validate_production_classifier_manifest(
                    out_of_scope_archive,
                    target_sha=self.TARGET_SHA,
                    require_out_of_scope=True,
                )["digest"],
                out_of_scope["digest"],
            )
            required_out_of_scope_cli = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"),
                    "manifest",
                    str(out_of_scope_archive),
                    "--target-sha",
                    self.TARGET_SHA,
                    "--require-out-of-scope",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                required_out_of_scope_cli.returncode,
                0,
                required_out_of_scope_cli.stderr,
            )
            for options in (
                {"allow_out_of_scope": True, "require_out_of_scope": True},
                {"allow_out_of_scope": True, "require_reconcile_source": True},
                {"allow_out_of_scope": True, "require_runtime_sensitive": True},
                {"allow_out_of_scope": True, "require_recovery_bootstrap": True},
            ):
                with self.subTest(out_of_scope_conflicting_options=options):
                    with self.assertRaises(ClassifierArtifactError):
                        validate_production_classifier_manifest(
                            out_of_scope_archive,
                            target_sha=self.TARGET_SHA,
                            **options,
                        )
            for key, value in (
                ("runtime_sensitive", True),
                ("deployable", True),
                ("fallback", True),
                ("expected_gates", list(FULL_GATE_IDS)),
                ("reason", "strict platform/docs-only change"),
                ("files", ["tools/../README.md"]),
                (
                    "files",
                    [*out_of_scope["files"], "platform/tools/runtime.py"],
                ),
            ):
                tampered = dict(out_of_scope, **{key: value})
                tampered["digest"] = manifest_digest(tampered)
                tampered_archive = self._write_production_classifier_archive(
                    root, tampered
                )
                with self.subTest(out_of_scope_tamper=key):
                    with self.assertRaises(ClassifierArtifactError):
                        validate_production_classifier_manifest(
                            tampered_archive,
                            target_sha=self.TARGET_SHA,
                            allow_out_of_scope=True,
                        )

    def test_storage_operations_autodeploy_validates_then_skips_dispatch(self) -> None:
        workflow = AUTO_DEPLOY_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("_is_storage_operations_only", workflow)
        self.assertIn("STORAGE_OPERATIONS_REASON", workflow)
        self.assertIn("--allow-out-of-scope", workflow)

        route = classify(
            sorted(STORAGE_OPERATIONS_FILES),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        outputs = self._run_auto_deploy_manifest_contract(route)
        self.assertEqual(outputs["route_storage_operations_only"], "true")
        self.assertEqual(outputs["route_recovery_bootstrap_only"], "false")
        self.assertEqual(outputs["route_candidate_packaging_only"], "false")
        self.assertEqual(outputs["route_deployable"], "false")
        out_of_scope_route = classify(
            ["README.md", "tools/maintenance.py"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        out_of_scope_outputs = self._run_auto_deploy_manifest_contract(
            out_of_scope_route
        )
        self.assertEqual(out_of_scope_outputs["route_class"], "out-of-scope")
        self.assertEqual(out_of_scope_outputs["route_out_of_scope_only"], "true")
        self.assertEqual(out_of_scope_outputs["route_deployable"], "false")

        step_start = workflow.index(
            "      - name: Verify tested SHA is current dev head\n"
        )
        run_marker = "        run: |\n"
        run_start = workflow.index(run_marker, step_start) + len(run_marker)
        run_end = workflow.index("\n      - name: ", run_start)
        gate_script = textwrap.dedent(workflow[run_start:run_end])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >> \"$FAKE_CURL_CALLS\"\n"
                "case \"$*\" in\n"
                "  *'/branches/dev'*) printf "
                "'{\"commit\":{\"sha\":\"%s\"}}\\n' "
                "\"${FAKE_BRANCH_SHA:-$TARGET_SHA}\" ;;\n"
                "  *) exit 91 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            fake_curl.chmod(0o700)
            output = root / "github-output"
            output.touch()
            curl_calls = root / "curl-calls"
            runner_temp = root / "runner-temp"
            runner_temp.mkdir()
            environment = {
                **os.environ,
                "PATH": f"{fake_bin}:{os.defpath}",
                "GITHUB_OUTPUT": str(output),
                "GITHUB_API_URL": "https://api.github.com",
                "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                "TARGET_SHA": self.TARGET_SHA,
                "FAKE_BRANCH_SHA": self.TARGET_SHA,
                "GH_TOKEN": "fixture-token",
                "RUNNER_TEMP": str(runner_temp),
                "FAKE_CURL_CALLS": str(curl_calls),
                "ROUTE_CLASS": "full",
                "ROUTE_DEPLOYABLE": "false",
                "ROUTE_RECOVERY_BOOTSTRAP_ONLY": "false",
                "ROUTE_CANDIDATE_PACKAGING_ONLY": "false",
                "ROUTE_STORAGE_OPERATIONS_ONLY": "true",
                "ROUTE_PROJECT_GUIDANCE_ONLY": "false",
                "ROUTE_PROJECT_GUIDANCE_RUNTIME_ONLY": "false",
                "ROUTE_OUT_OF_SCOPE_ONLY": "false",
                "ROUTE_FALLBACK": "false",
            }
            completed = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", gate_script],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn(
                "no application deployment or recovery action required",
                completed.stdout,
            )
            self.assertEqual(output.read_text(encoding="utf-8").strip(), "deploy=false")
            calls = curl_calls.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 1)
            self.assertIn("/branches/dev", calls[0])
            self.assertIn("--retry 3", calls[0])
            self.assertIn("--retry-delay 1", calls[0])
            self.assertIn("--retry-max-time 15", calls[0])
            self.assertIn("--connect-timeout 5", calls[0])
            self.assertIn("--max-time 10", calls[0])
            self.assertNotIn("--retry-all-errors", calls[0])
            self.assertNotIn("--location", calls[0])
            self.assertNotIn("/workflows/platform-production-deploy.yml/dispatches", calls[0])

            output.write_text("", encoding="utf-8")
            curl_calls.write_text("", encoding="utf-8")
            environment.update(
                {
                    "FAKE_BRANCH_SHA": "0" * 40,
                    "ROUTE_CLASS": "full",
                    "ROUTE_DEPLOYABLE": "true",
                    "ROUTE_STORAGE_OPERATIONS_ONLY": "false",
                    "ROUTE_PROJECT_GUIDANCE_ONLY": "false",
                    "ROUTE_PROJECT_GUIDANCE_RUNTIME_ONLY": "false",
                    "ROUTE_OUT_OF_SCOPE_ONLY": "false",
                }
            )
            stale_head_gate = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", gate_script],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(stale_head_gate.returncode, 0, stale_head_gate.stderr)
            self.assertIn(
                "Skipping stale successful CI result", stale_head_gate.stdout
            )
            self.assertEqual(output.read_text(encoding="utf-8").strip(), "deploy=false")
            calls = curl_calls.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 1)
            self.assertIn("/branches/dev", calls[0])
            self.assertNotIn("/workflows/platform-production-deploy.yml/dispatches", calls[0])

            output.write_text("", encoding="utf-8")
            curl_calls.write_text("", encoding="utf-8")
            environment.update(
                {
                    "FAKE_BRANCH_SHA": self.TARGET_SHA,
                    "ROUTE_CLASS": "out-of-scope",
                    "ROUTE_DEPLOYABLE": "false",
                    "ROUTE_STORAGE_OPERATIONS_ONLY": "false",
                    "ROUTE_OUT_OF_SCOPE_ONLY": "true",
                }
            )
            out_of_scope_gate = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", gate_script],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(out_of_scope_gate.returncode, 0, out_of_scope_gate.stderr)
            self.assertIn("no application deployment or baseline reconciliation", out_of_scope_gate.stdout)
            self.assertEqual(output.read_text(encoding="utf-8").strip(), "deploy=false")
            self.assertEqual(len(curl_calls.read_text(encoding="utf-8").splitlines()), 1)

            output.write_text("", encoding="utf-8")
            curl_calls.write_text("", encoding="utf-8")
            environment.update(
                {
                    "ROUTE_CLASS": "full",
                    "ROUTE_DEPLOYABLE": "false",
                    "ROUTE_STORAGE_OPERATIONS_ONLY": "false",
                    "ROUTE_PROJECT_GUIDANCE_ONLY": "true",
                    "ROUTE_PROJECT_GUIDANCE_RUNTIME_ONLY": "false",
                    "ROUTE_OUT_OF_SCOPE_ONLY": "false",
                    "ROUTE_FALLBACK": "false",
                }
            )
            project_guidance_gate = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", gate_script],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                project_guidance_gate.returncode,
                0,
                project_guidance_gate.stderr,
            )
            self.assertIn(
                "Project-guidance route validated",
                project_guidance_gate.stdout,
            )
            self.assertEqual(output.read_text(encoding="utf-8").strip(), "deploy=false")
            calls = curl_calls.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 1)
            self.assertIn("/branches/dev", calls[0])
            self.assertNotIn("/workflows/platform-production-deploy.yml/dispatches", calls[0])

            output.write_text("", encoding="utf-8")
            curl_calls.write_text("", encoding="utf-8")
            environment.update(
                {
                    "ROUTE_CLASS": "full",
                    "ROUTE_DEPLOYABLE": "false",
                    "ROUTE_STORAGE_OPERATIONS_ONLY": "false",
                    "ROUTE_PROJECT_GUIDANCE_ONLY": "false",
                    "ROUTE_PROJECT_GUIDANCE_RUNTIME_ONLY": "true",
                    "ROUTE_OUT_OF_SCOPE_ONLY": "false",
                    "ROUTE_FALLBACK": "false",
                }
            )
            runtime_guidance_gate = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", gate_script],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                runtime_guidance_gate.returncode,
                0,
                runtime_guidance_gate.stderr,
            )
            self.assertIn("Project-guidance route validated", runtime_guidance_gate.stdout)
            self.assertEqual(output.read_text(encoding="utf-8").strip(), "deploy=false")
            calls = curl_calls.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 1)
            self.assertNotIn("/workflows/platform-production-deploy.yml/dispatches", calls[0])

    def test_recovery_producer_storage_route_emits_bound_receipt_inputs(self) -> None:
        blocks = _workflow_python_blocks(
            RECOVERY_BUILD_WORKFLOW,
            "Download and validate exact security route artifact",
        )
        self.assertEqual(len(blocks), 1)
        self.assertEqual(
            _python_set_assignment(blocks[0], "storage_files"),
            set(STORAGE_OPERATIONS_FILES),
        )
        self.assertEqual(
            _python_set_assignment(blocks[0], "triggers"),
            set(STORAGE_OPERATIONS_TRIGGER_FILES),
        )
        manifest = classify(
            sorted(STORAGE_OPERATIONS_FILES),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        encoded = base64.b64encode(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        ).decode("ascii")
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            completed = subprocess.run(
                [sys.executable, "-I", "-", encoded, str(output), self.TARGET_SHA],
                input=blocks[0],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(values["route_skip"], "true")
            self.assertEqual(values["route_family"], "storage-operations")
            self.assertEqual(values["classifier_digest"], manifest["digest"])
            expected_files_digest = hashlib.sha256(
                json.dumps(sorted(manifest["files"]), separators=(",", ":")).encode()
            ).hexdigest()
            self.assertEqual(values["route_files_sha256"], expected_files_digest)

            receipt_blocks = _workflow_python_blocks(
                RECOVERY_BUILD_WORKFLOW, "Write exact non-deployable route skip receipt"
            )
            self.assertEqual(len(receipt_blocks), 1)
            receipt_path = Path(temporary) / "receipt.json"
            receipt_environment = {
                **os.environ,
                "SOURCE_SHA": self.TARGET_SHA,
                "SECURITY_RUN_ID": "77",
                "SECURITY_RUN_ATTEMPT": "3",
                "RECOVERY_BUILD_RUN_ID": "401",
                "RECOVERY_BUILD_RUN_ATTEMPT": "2",
                "ROUTE_FAMILY": values["route_family"],
                "CLASSIFIER_DIGEST": values["classifier_digest"],
                "ROUTE_FILES_SHA256": values["route_files_sha256"],
            }
            receipt_created = subprocess.run(
                [sys.executable, "-I", "-", str(receipt_path)],
                input=receipt_blocks[0], text=True, capture_output=True,
                check=False, env=receipt_environment,
            )
            self.assertEqual(receipt_created.returncode, 0, receipt_created.stderr)
            emitted_receipt = json.loads(receipt_path.read_text(encoding="ascii"))
            self.assertEqual(emitted_receipt["schema"], 2)
            self.assertEqual(emitted_receipt["kind"], "platform-recovery-bootstrap-skip")
            self.assertEqual(emitted_receipt["route_family"], "storage-operations")
            self.assertEqual(emitted_receipt["security_run_id"], "77")
            self.assertEqual(stat.S_IMODE(receipt_path.stat().st_mode), 0o600)

            changed = dict(manifest)
            changed["files"] = [*manifest["files"], "platform/tools/unreviewed.py"]
            changed["digest"] = manifest_digest(changed)
            encoded_changed = base64.b64encode(
                json.dumps(changed, sort_keys=True, separators=(",", ":")).encode()
            ).decode("ascii")
            rejected = subprocess.run(
                [sys.executable, "-I", "-", encoded_changed, str(output), self.TARGET_SHA],
                input=blocks[0],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(rejected.returncode, 0)

    def test_recovery_producer_docs_only_emits_authenticated_noop_not_bundle(self) -> None:
        recovery_workflow = RECOVERY_BUILD_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("--allow-out-of-scope", recovery_workflow)
        self.assertIn("--allow-candidate-packaging", recovery_workflow)
        self.assertIn("--allow-project-guidance", recovery_workflow)
        route_blocks = _workflow_python_blocks(
            RECOVERY_BUILD_WORKFLOW,
            "Download and validate exact security route artifact",
        )
        self.assertEqual(len(route_blocks), 1)
        docs_manifest = classify(
            ["platform/docs/operations-runbook.md"],
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        docs_encoded = base64.b64encode(
            json.dumps(docs_manifest, sort_keys=True, separators=(",", ":")).encode()
        ).decode("ascii")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "docs-output"
            docs_run = subprocess.run(
                [sys.executable, "-I", "-", docs_encoded, str(output), self.TARGET_SHA],
                input=route_blocks[0], text=True, capture_output=True, check=False,
            )
            self.assertEqual(docs_run.returncode, 0, docs_run.stderr)
            docs_outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual(docs_outputs["route_skip"], "true")
            self.assertEqual(docs_outputs["route_family"], "docs-only")
            self.assertEqual(docs_outputs["classifier_digest"], docs_manifest["digest"])

            receipt_blocks = _workflow_python_blocks(
                RECOVERY_BUILD_WORKFLOW,
                "Write exact non-deployable route skip receipt",
            )
            receipt_path = root / "docs-receipt.json"
            receipt_env = {
                **os.environ,
                "SOURCE_SHA": self.TARGET_SHA,
                "SECURITY_RUN_ID": "77",
                "SECURITY_RUN_ATTEMPT": "3",
                "RECOVERY_BUILD_RUN_ID": "401",
                "RECOVERY_BUILD_RUN_ATTEMPT": "2",
                "ROUTE_FAMILY": "docs-only",
                "CLASSIFIER_DIGEST": docs_outputs["classifier_digest"],
                "ROUTE_FILES_SHA256": docs_outputs["route_files_sha256"],
            }
            receipt_run = subprocess.run(
                [sys.executable, "-I", "-", str(receipt_path)],
                input=receipt_blocks[0], text=True, capture_output=True,
                check=False, env=receipt_env,
            )
            self.assertEqual(receipt_run.returncode, 0, receipt_run.stderr)
            receipt = json.loads(receipt_path.read_text(encoding="ascii"))
            self.assertEqual(receipt["route_family"], "docs-only")
            self.assertEqual(receipt["classifier_digest"], docs_manifest["digest"])
            self.assertEqual(receipt["route_files_sha256"], docs_outputs["route_files_sha256"])
            self.assertEqual(stat.S_IMODE(receipt_path.stat().st_mode), 0o600)

            out_of_scope_manifest = classify(
                ["README.md", "tools/maintenance.py"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            out_of_scope_encoded = base64.b64encode(
                json.dumps(
                    out_of_scope_manifest,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).decode("ascii")
            out_of_scope_output = root / "out-of-scope-output"
            out_of_scope_run = subprocess.run(
                [sys.executable, "-I", "-", out_of_scope_encoded, str(out_of_scope_output), self.TARGET_SHA],
                input=route_blocks[0],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(out_of_scope_run.returncode, 0, out_of_scope_run.stderr)
            out_of_scope_values = dict(
                line.split("=", 1) for line in out_of_scope_output.read_text().splitlines()
            )
            self.assertEqual(out_of_scope_values["route_skip"], "true")
            self.assertEqual(out_of_scope_values["route_family"], "out-of-scope")
            self.assertEqual(
                out_of_scope_values["classifier_digest"], out_of_scope_manifest["digest"]
            )
            out_of_scope_receipt_path = root / "out-of-scope-receipt.json"
            out_of_scope_env = {
                **os.environ,
                "SOURCE_SHA": self.TARGET_SHA,
                "SECURITY_RUN_ID": "77",
                "SECURITY_RUN_ATTEMPT": "3",
                "RECOVERY_BUILD_RUN_ID": "401",
                "RECOVERY_BUILD_RUN_ATTEMPT": "2",
                "ROUTE_FAMILY": "out-of-scope",
                "CLASSIFIER_DIGEST": out_of_scope_values["classifier_digest"],
                "ROUTE_FILES_SHA256": out_of_scope_values["route_files_sha256"],
            }
            out_of_scope_receipt_created = subprocess.run(
                [sys.executable, "-I", "-", str(out_of_scope_receipt_path)],
                input=receipt_blocks[0],
                text=True,
                capture_output=True,
                check=False,
                env=out_of_scope_env,
            )
            self.assertEqual(
                out_of_scope_receipt_created.returncode,
                0,
                out_of_scope_receipt_created.stderr,
            )
            out_of_scope_receipt = json.loads(
                out_of_scope_receipt_path.read_text(encoding="ascii")
            )
            self.assertEqual(out_of_scope_receipt["route_family"], "out-of-scope")
            self.assertEqual(
                out_of_scope_receipt["classifier_digest"], out_of_scope_manifest["digest"]
            )
            self.assertEqual(
                stat.S_IMODE(out_of_scope_receipt_path.stat().st_mode), 0o600
            )

            candidate_manifest = classify(
                sorted(CANDIDATE_PACKAGING_FILES),
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            candidate_encoded = base64.b64encode(
                json.dumps(
                    candidate_manifest,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).decode("ascii")
            candidate_output = root / "candidate-output"
            candidate_run = subprocess.run(
                [sys.executable, "-I", "-", candidate_encoded, str(candidate_output), self.TARGET_SHA],
                input=route_blocks[0],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(candidate_run.returncode, 0, candidate_run.stderr)
            candidate_values = dict(
                line.split("=", 1)
                for line in candidate_output.read_text(encoding="ascii").splitlines()
            )
            self.assertEqual(candidate_values["route_skip"], "true")
            self.assertEqual(candidate_values["route_family"], "candidate-packaging")
            self.assertEqual(candidate_values["classifier_digest"], candidate_manifest["digest"])
            candidate_receipt_path = root / "candidate-receipt.json"
            candidate_env = {
                **os.environ,
                "SOURCE_SHA": self.TARGET_SHA,
                "SECURITY_RUN_ID": "77",
                "SECURITY_RUN_ATTEMPT": "3",
                "RECOVERY_BUILD_RUN_ID": "401",
                "RECOVERY_BUILD_RUN_ATTEMPT": "2",
                "ROUTE_FAMILY": "candidate-packaging",
                "CLASSIFIER_DIGEST": candidate_values["classifier_digest"],
                "ROUTE_FILES_SHA256": candidate_values["route_files_sha256"],
            }
            candidate_receipt_run = subprocess.run(
                [sys.executable, "-I", "-", str(candidate_receipt_path)],
                input=receipt_blocks[0],
                text=True,
                capture_output=True,
                check=False,
                env=candidate_env,
            )
            self.assertEqual(
                candidate_receipt_run.returncode, 0, candidate_receipt_run.stderr
            )
            candidate_receipt = json.loads(
                candidate_receipt_path.read_text(encoding="ascii")
            )
            self.assertEqual(candidate_receipt["route_family"], "candidate-packaging")
            self.assertEqual(
                candidate_receipt["classifier_digest"], candidate_manifest["digest"]
            )
            self.assertEqual(
                candidate_receipt["route_files_sha256"],
                candidate_values["route_files_sha256"],
            )
            self.assertEqual(stat.S_IMODE(candidate_receipt_path.stat().st_mode), 0o600)

            project_guidance_manifest = classify(
                [
                    ".agents/skills/platform-code-change-verification/SKILL.md",
                    ".agents/skills/platform-storage-retention/SKILL.md",
                    "platform/docs/test-suite-governance.md",
                ],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            project_guidance_encoded = base64.b64encode(
                json.dumps(
                    project_guidance_manifest,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).decode("ascii")
            trusted_tools = root / "trusted-source" / "platform" / "tools"
            trusted_tools.parent.mkdir(parents=True)
            trusted_tools.symlink_to(REPO_ROOT / "platform" / "tools", target_is_directory=True)
            project_guidance_output = root / "project-guidance-output"
            project_guidance_run = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-",
                    project_guidance_encoded,
                    str(project_guidance_output),
                    self.TARGET_SHA,
                ],
                input=route_blocks[0],
                cwd=root,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                project_guidance_run.returncode, 0, project_guidance_run.stderr
            )
            project_guidance_values = dict(
                line.split("=", 1)
                for line in project_guidance_output.read_text().splitlines()
            )
            self.assertEqual(project_guidance_values["route_skip"], "true")
            self.assertEqual(
                project_guidance_values["route_family"], "project-guidance-runtime-sensitive"
            )
            project_guidance_receipt_path = root / "project-guidance-receipt.json"
            project_guidance_env = {
                **os.environ,
                "SOURCE_SHA": self.TARGET_SHA,
                "SECURITY_RUN_ID": "77",
                "SECURITY_RUN_ATTEMPT": "3",
                "RECOVERY_BUILD_RUN_ID": "401",
                "RECOVERY_BUILD_RUN_ATTEMPT": "2",
                "ROUTE_FAMILY": "project-guidance-runtime-sensitive",
                "CLASSIFIER_DIGEST": project_guidance_values["classifier_digest"],
                "ROUTE_FILES_SHA256": project_guidance_values["route_files_sha256"],
            }
            project_guidance_receipt_run = subprocess.run(
                [sys.executable, "-I", "-", str(project_guidance_receipt_path)],
                input=receipt_blocks[0],
                text=True,
                capture_output=True,
                check=False,
                env=project_guidance_env,
            )
            self.assertEqual(
                project_guidance_receipt_run.returncode,
                0,
                project_guidance_receipt_run.stderr,
            )
            project_guidance_receipt = json.loads(
                project_guidance_receipt_path.read_text(encoding="ascii")
            )
            self.assertEqual(
                project_guidance_receipt["route_family"], "project-guidance-runtime-sensitive"
            )
            self.assertEqual(
                stat.S_IMODE(project_guidance_receipt_path.stat().st_mode), 0o600
            )

            workflow = yaml.safe_load(RECOVERY_BUILD_WORKFLOW.read_text(encoding="utf-8"))
            steps = workflow["jobs"]["build"]["steps"]
            for name in (
                "Build and validate deterministic recovery bundle",
                "Attest immutable recovery bundle (producer B)",
                "Upload immutable recovery bundle",
            ):
                step = next(item for item in steps if item.get("name") == name)
                self.assertEqual(step["if"], "steps.route.outputs.route_skip != 'true'")
            for name in (
                "Write exact non-deployable route skip receipt",
                "Attest exact non-deployable route skip receipt",
                "Upload exact non-deployable route skip receipt",
            ):
                step = next(item for item in steps if item.get("name") == name)
                self.assertEqual(step["if"], "steps.route.outputs.route_skip == 'true'")
            self.assertIn(
                "--allow-candidate-packaging",
                next(
                    step["run"]
                    for step in steps
                    if step.get("name") == "Download and validate exact security route artifact"
                ),
            )
            self.assertIn(
                "--allow-project-guidance",
                next(
                    step["run"]
                    for step in steps
                    if step.get("name") == "Download and validate exact security route artifact"
                ),
            )

            mixed = classify(
                ["platform/docs/operations-runbook.md", "platform/tools/runtime.py"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            mixed_output = root / "mixed-output"
            mixed_encoded = base64.b64encode(
                json.dumps(mixed, sort_keys=True, separators=(",", ":")).encode()
            ).decode("ascii")
            mixed_run = subprocess.run(
                [sys.executable, "-I", "-", mixed_encoded, str(mixed_output), self.TARGET_SHA],
                input=route_blocks[0], text=True, capture_output=True, check=False,
            )
            self.assertEqual(mixed_run.returncode, 0, mixed_run.stderr)
            mixed_values = dict(line.split("=", 1) for line in mixed_output.read_text().splitlines())
            self.assertEqual(mixed_values["route_skip"], "false")

    def test_recovery_publisher_receipt_selection_is_closed(self) -> None:
        blocks = _workflow_python_blocks(
            RECOVERY_PUBLISH_WORKFLOW,
            "Fetch exact producer and publisher attempt metadata",
        )
        self.assertGreaterEqual(len(blocks), 2)
        selector = blocks[0]
        producer_id = 401
        attempt = 2
        source_sha = self.TARGET_SHA
        producer_sha = "b" * 40
        repository_id = 11223344
        receipt_name = (
            f"platform-recovery-bootstrap-skip-storage-operations-{source_sha}-77-3-"
            f"{producer_id}-{attempt}.json"
        )
        base_run = {
            "id": producer_id,
            "run_attempt": attempt,
            "status": "completed",
            "conclusion": "success",
            "event": "workflow_run",
            "head_branch": "dev",
            "head_sha": producer_sha,
            "name": "Platform production recovery bootstrap build",
            "path": ".github/workflows/platform-production-recovery-bootstrap-build.yml",
            "repository": {"id": repository_id, "full_name": "StrayForest/old_sparky"},
        }
        receipt_row = {
            "id": 9001,
            "name": receipt_name,
            "expired": False,
            "digest": "sha256:" + "b" * 64,
            "workflow_run": {
                "id": producer_id,
                "head_sha": producer_sha,
                "repository_id": repository_id,
                "head_repository_id": repository_id,
            },
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.touch()
            (root / "producer-run.json").write_text(json.dumps(base_run))
            (root / "producer-jobs.json").write_text(json.dumps({
                "total_count": 1,
                "jobs": [{"id": 5, "name": "Build retained-release recovery bootstrap evidence",
                          "run_id": producer_id, "run_attempt": attempt, "head_sha": producer_sha,
                          "status": "completed", "conclusion": "success"}],
            }))
            def select(rows: list[dict[str, object]]) -> subprocess.CompletedProcess[str]:
                (root / "producer-artifacts.json").write_text(
                    json.dumps({"total_count": len(rows), "artifacts": rows})
                )
                return subprocess.run(
                    [sys.executable, "-I", "-", str(root), str(output)],
                    input=selector,
                    text=True,
                    capture_output=True,
                    check=False,
                    env={
                        **os.environ,
                        "PRODUCER_RUN_ID": str(producer_id),
                        "PRODUCER_RUN_ATTEMPT": str(attempt),
                        "PRODUCER_WORKFLOW": "Platform production recovery bootstrap build",
                        "PRODUCER_WORKFLOW_PATH": ".github/workflows/platform-production-recovery-bootstrap-build.yml",
                        "REPOSITORY": "StrayForest/old_sparky",
                    },
                )
            selected = select([receipt_row])
            self.assertEqual(selected.returncode, 0, selected.stderr)
            selected_outputs = output.read_text(encoding="ascii")
            self.assertIn("route_skip=true", selected_outputs)
            self.assertIn("route_family=storage-operations", selected_outputs)
            self.assertIn("route_receipt_artifact_id=9001", selected_outputs)
            docs_receipt_row = json.loads(json.dumps(receipt_row))
            docs_receipt_row["name"] = receipt_name.replace(
                "skip-storage-operations-", "skip-docs-only-"
            )
            output.write_text("", encoding="ascii")
            docs_selected = select([docs_receipt_row])
            self.assertEqual(docs_selected.returncode, 0, docs_selected.stderr)
            self.assertIn("route_family=docs-only", output.read_text(encoding="ascii"))
            out_of_scope_receipt_row = json.loads(json.dumps(receipt_row))
            out_of_scope_receipt_row["name"] = receipt_name.replace(
                "skip-storage-operations-", "skip-out-of-scope-"
            )
            output.write_text("", encoding="ascii")
            out_of_scope_selected = select([out_of_scope_receipt_row])
            self.assertEqual(
                out_of_scope_selected.returncode, 0, out_of_scope_selected.stderr
            )
            self.assertIn(
                "route_family=out-of-scope", output.read_text(encoding="ascii")
            )
            candidate_receipt_row = json.loads(json.dumps(receipt_row))
            candidate_receipt_row["name"] = receipt_name.replace(
                "skip-storage-operations-", "skip-candidate-packaging-"
            )
            output.write_text("", encoding="ascii")
            candidate_selected = select([candidate_receipt_row])
            self.assertEqual(candidate_selected.returncode, 0, candidate_selected.stderr)
            self.assertIn(
                "route_family=candidate-packaging", output.read_text(encoding="ascii")
            )
            project_guidance_receipt_row = json.loads(json.dumps(receipt_row))
            project_guidance_receipt_row["name"] = receipt_name.replace(
                "skip-storage-operations-", "skip-project-guidance-"
            )
            output.write_text("", encoding="ascii")
            project_guidance_selected = select([project_guidance_receipt_row])
            self.assertEqual(
                project_guidance_selected.returncode,
                0,
                project_guidance_selected.stderr,
            )
            self.assertIn(
                "route_family=project-guidance",
                output.read_text(encoding="ascii"),
            )
            wrong_attempt_name = json.loads(json.dumps(receipt_row))
            wrong_attempt_name["name"] = wrong_attempt_name["name"].rsplit("-", 1)[0] + "-3.json"
            self.assertNotEqual(select([wrong_attempt_name]).returncode, 0)
            base_run["run_attempt"] = attempt + 1
            (root / "producer-run.json").write_text(json.dumps(base_run))
            self.assertNotEqual(select([receipt_row]).returncode, 0)
            base_run["run_attempt"] = attempt
            (root / "producer-run.json").write_text(json.dumps(base_run))

            output.write_text("", encoding="ascii")
            bundle_row = {
                "id": 9003,
                "name": f"platform-recovery-bootstrap-{source_sha}-77-3-{producer_id}-{attempt}.zip",
                "expired": False,
                "digest": "sha256:" + "c" * 64,
                "workflow_run": receipt_row["workflow_run"],
            }
            ordinary = select([bundle_row])
            self.assertEqual(ordinary.returncode, 0, ordinary.stderr)
            self.assertIn("route_skip=false", output.read_text(encoding="ascii"))

            stale_receipt = {
                **receipt_row,
                "name": f"platform-recovery-bootstrap-skip-storage-operations-{source_sha}-76-2-{producer_id}-1.json",
            "workflow_run": {
                "id": producer_id,
                "head_sha": producer_sha,
                "repository_id": repository_id,
                "head_repository_id": repository_id,
                },
            }
            output.write_text("", encoding="ascii")
            prior_receipt_with_bundle = select([stale_receipt, bundle_row])
            self.assertEqual(prior_receipt_with_bundle.returncode, 0, prior_receipt_with_bundle.stderr)
            self.assertIn("route_skip=false", output.read_text(encoding="ascii"))
            output.write_text("", encoding="ascii")
            prior_and_current_receipt = select([stale_receipt, receipt_row])
            self.assertEqual(prior_and_current_receipt.returncode, 0, prior_and_current_receipt.stderr)
            self.assertIn("route_skip=true", output.read_text(encoding="ascii"))

            for invalid_rows in ([receipt_row, receipt_row], [receipt_row, {
                "id": 9002,
                "name": f"platform-recovery-bootstrap-{source_sha}-77-3-{producer_id}-{attempt}.zip",
            }]):
                rejected = select(invalid_rows)
                self.assertNotEqual(rejected.returncode, 0)

            for misbound_field, misbound_value in (
                ("repository_id", repository_id + 1),
                ("head_repository_id", repository_id + 1),
                ("run_attempt", attempt + 1),
            ):
                bad_receipt = json.loads(json.dumps(receipt_row))
                bad_receipt["workflow_run"][misbound_field] = misbound_value
                self.assertNotEqual(select([bad_receipt]).returncode, 0)
            missing_repository = json.loads(json.dumps(receipt_row))
            del missing_repository["workflow_run"]["repository_id"]
            self.assertNotEqual(select([missing_repository]).returncode, 0)
            missing_head_repository = json.loads(json.dumps(receipt_row))
            del missing_head_repository["workflow_run"]["head_repository_id"]
            self.assertNotEqual(select([missing_head_repository]).returncode, 0)

            missing = select([])
            self.assertNotEqual(missing.returncode, 0)

    def test_recovery_publisher_receipt_and_classifier_proof_reject_tampering(self) -> None:
        recovery_publisher_workflow = RECOVERY_PUBLISH_WORKFLOW.read_text(
            encoding="utf-8"
        )
        self.assertIn("--require-out-of-scope", recovery_publisher_workflow)
        self.assertIn("--require-candidate-packaging", recovery_publisher_workflow)
        self.assertIn("--require-project-guidance", recovery_publisher_workflow)
        self.assertIn(
            "PUBLISHER_WORKFLOW_SHA: ${{ github.workflow_sha }}",
            recovery_publisher_workflow,
        )
        self.assertIn("ref: ${{ env.PUBLISHER_WORKFLOW_SHA }}", recovery_publisher_workflow)
        blocks = _workflow_python_blocks(
            RECOVERY_PUBLISH_WORKFLOW,
            "Authenticate route skip receipt and parent classifier proof",
        )
        self.assertEqual(len(blocks), 3)
        self.assertEqual(
            _python_set_assignment(blocks[2], "allowed"),
            set(STORAGE_OPERATIONS_FILES),
        )
        self.assertEqual(
            _python_set_assignment(blocks[2], "triggers"),
            set(STORAGE_OPERATIONS_TRIGGER_FILES),
        )
        self.assertIn(
            'Path("trusted-source/platform/tools").resolve()', blocks[2]
        )
        self.assertIn(
            "from platform_ci_classifier import _is_candidate_packaging_only",
            blocks[2],
        )
        manifest = classify(
            sorted(STORAGE_OPERATIONS_FILES),
            event="push",
            target_sha=self.TARGET_SHA,
            branch="dev",
        )
        receipt = {
            "schema": 2,
            "kind": "platform-recovery-bootstrap-skip",
            "route_family": "storage-operations",
            "source_sha": self.TARGET_SHA,
            "security_run_id": "77",
            "security_run_attempt": "3",
            "producer_run_id": "401",
            "producer_run_attempt": "2",
            "classifier_digest": manifest["digest"],
            "route_files_sha256": hashlib.sha256(
                json.dumps(sorted(manifest["files"]), separators=(",", ":")).encode()
            ).hexdigest(),
        }
        receipt_name = f"platform-recovery-bootstrap-skip-storage-operations-{self.TARGET_SHA}-77-3-401-2.json"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            output.touch()
            trusted_tools = root / "trusted-source" / "platform" / "tools"
            trusted_tools.mkdir(parents=True)
            for name in (
                "platform_ci_classifier.py",
                "platform_workflow_provenance.py",
            ):
                (trusted_tools / name).write_bytes(
                    (REPO_ROOT / "platform" / "tools" / name).read_bytes()
                )
            self.assertFalse(trusted_tools.is_symlink())
            def receipt_check(
                payload: dict[str, object],
                *,
                family: str = "storage-operations",
                name: str | None = None,
            ) -> subprocess.CompletedProcess[str]:
                expected_name = name or receipt_name
                zip_path = root / "receipt.zip"
                info = zipfile.ZipInfo(expected_name)
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o600) << 16
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as archive:
                    archive.writestr(info, json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
                return subprocess.run(
                    [sys.executable, "-I", "-", str(zip_path), expected_name, "401", "2", family, str(output)],
                    input=blocks[0], text=True, capture_output=True, check=False,
                )
            accepted = receipt_check(receipt)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            tampered_receipt = dict(receipt, route_family="docs-only")
            self.assertNotEqual(receipt_check(tampered_receipt).returncode, 0)

            encoded = base64.b64encode(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
            ).decode("ascii")
            environment = {
                **os.environ,
                "SOURCE_SHA": self.TARGET_SHA,
                "ROUTE_FAMILY": "storage-operations",
                "CLASSIFIER_DIGEST": str(receipt["classifier_digest"]),
                "ROUTE_FILES_SHA256": str(receipt["route_files_sha256"]),
            }
            proof = subprocess.run(
                [sys.executable, "-I", "-", encoded, str(output), "storage-operations"],
                input=blocks[2], text=True, capture_output=True, check=False, env=environment,
            )
            self.assertEqual(proof.returncode, 0, proof.stderr)
            tampered = dict(manifest, runtime_sensitive=False)
            tampered["digest"] = manifest_digest(tampered)
            tampered_encoded = base64.b64encode(
                json.dumps(tampered, sort_keys=True, separators=(",", ":")).encode()
            ).decode("ascii")
            rejected = subprocess.run(
                [sys.executable, "-I", "-", tampered_encoded, str(output), "storage-operations"],
                input=blocks[2], text=True, capture_output=True, check=False, env=environment,
            )
            self.assertNotEqual(rejected.returncode, 0)

            project_guidance_manifest = classify(
                [
                    ".agents/skills/platform-code-change-verification/SKILL.md",
                    ".agents/skills/platform-storage-retention/SKILL.md",
                    "platform/docs/test-suite-governance.md",
                ],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            project_guidance_receipt = {
                **receipt,
                "route_family": "project-guidance-runtime-sensitive",
                "classifier_digest": project_guidance_manifest["digest"],
                "route_files_sha256": hashlib.sha256(
                    json.dumps(
                        sorted(project_guidance_manifest["files"]),
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
            }
            project_guidance_name = (
                f"platform-recovery-bootstrap-skip-project-guidance-runtime-sensitive-{self.TARGET_SHA}-77-3-401-2.json"
            )
            project_receipt_accepted = receipt_check(
                project_guidance_receipt,
                family="project-guidance-runtime-sensitive",
                name=project_guidance_name,
            )
            self.assertEqual(
                project_receipt_accepted.returncode,
                0,
                project_receipt_accepted.stderr,
            )
            project_encoded = base64.b64encode(
                json.dumps(
                    project_guidance_manifest,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).decode("ascii")
            project_environment = {
                **os.environ,
                "SOURCE_SHA": self.TARGET_SHA,
                "ROUTE_FAMILY": "project-guidance-runtime-sensitive",
                "CLASSIFIER_DIGEST": str(project_guidance_receipt["classifier_digest"]),
                "ROUTE_FILES_SHA256": str(project_guidance_receipt["route_files_sha256"]),
            }
            project_proof = subprocess.run(
                [sys.executable, "-I", "-", project_encoded, str(output), "project-guidance-runtime-sensitive"],
                input=blocks[2],
                cwd=root,
                text=True,
                capture_output=True,
                check=False,
                env=project_environment,
            )
            self.assertEqual(project_proof.returncode, 0, project_proof.stderr)
            tampered_project = dict(project_guidance_manifest)
            tampered_project["files"] = [
                *tampered_project["files"],
                ".agents/skills/unowned/SKILL.md",
            ]
            tampered_project["digest"] = manifest_digest(tampered_project)
            tampered_project_encoded = base64.b64encode(
                json.dumps(
                    tampered_project,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).decode("ascii")
            rejected_project = subprocess.run(
                [sys.executable, "-I", "-", tampered_project_encoded, str(output), "project-guidance-runtime-sensitive"],
                input=blocks[2],
                cwd=root,
                text=True,
                capture_output=True,
                check=False,
                env=project_environment,
            )
            self.assertNotEqual(rejected_project.returncode, 0)

            docs_manifest = classify(
                ["platform/docs/operations-runbook.md"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            docs_receipt = {
                **receipt,
                "route_family": "docs-only",
                "classifier_digest": docs_manifest["digest"],
                "route_files_sha256": hashlib.sha256(
                    json.dumps(sorted(docs_manifest["files"]), separators=(",", ":")).encode()
                ).hexdigest(),
            }
            docs_receipt_name = f"platform-recovery-bootstrap-skip-docs-only-{self.TARGET_SHA}-77-3-401-2.json"
            docs_selected = subprocess.run(
                [sys.executable, "-I", "-", str(root / "docs-receipt.zip"), docs_receipt_name, "401", "2", "docs-only", str(output)],
                input=blocks[0], text=True, capture_output=True, check=False,
            )
            # The independently exercised parser must reject a missing archive;
            # now supply the exact one-member docs receipt and check it accepts.
            self.assertNotEqual(docs_selected.returncode, 0)
            docs_info = zipfile.ZipInfo(docs_receipt_name)
            docs_info.create_system = 3
            docs_info.external_attr = (stat.S_IFREG | 0o600) << 16
            with zipfile.ZipFile(root / "docs-receipt.zip", "w", compression=zipfile.ZIP_STORED) as archive:
                archive.writestr(docs_info, json.dumps(docs_receipt, sort_keys=True, separators=(",", ":")).encode())
            docs_selected = subprocess.run(
                [sys.executable, "-I", "-", str(root / "docs-receipt.zip"), docs_receipt_name, "401", "2", "docs-only", str(output)],
                input=blocks[0], text=True, capture_output=True, check=False,
            )
            self.assertEqual(docs_selected.returncode, 0, docs_selected.stderr)

            docs_encoded = base64.b64encode(
                json.dumps(docs_manifest, sort_keys=True, separators=(",", ":")).encode()
            ).decode("ascii")
            docs_env = {
                **environment,
                "ROUTE_FAMILY": "docs-only",
                "CLASSIFIER_DIGEST": str(docs_manifest["digest"]),
                "ROUTE_FILES_SHA256": str(docs_receipt["route_files_sha256"]),
            }
            docs_proof = subprocess.run(
                [sys.executable, "-I", "-", docs_encoded, str(output), "docs-only"],
                input=blocks[2], text=True, capture_output=True, check=False, env=docs_env,
            )
            self.assertEqual(docs_proof.returncode, 0, docs_proof.stderr)

            out_of_scope_manifest = classify(
                ["README.md", "tools/maintenance.py"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            out_of_scope_encoded = base64.b64encode(
                json.dumps(
                    out_of_scope_manifest,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).decode("ascii")
            out_of_scope_receipt = {
                **receipt,
                "route_family": "out-of-scope",
                "classifier_digest": out_of_scope_manifest["digest"],
                "route_files_sha256": hashlib.sha256(
                    json.dumps(
                        sorted(out_of_scope_manifest["files"]),
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
            }
            out_of_scope_receipt_name = (
                f"platform-recovery-bootstrap-skip-out-of-scope-"
                f"{self.TARGET_SHA}-77-3-401-2.json"
            )
            out_of_scope_receipt_zip = root / "out-of-scope-receipt.zip"
            out_of_scope_info = zipfile.ZipInfo(out_of_scope_receipt_name)
            out_of_scope_info.create_system = 3
            out_of_scope_info.external_attr = (stat.S_IFREG | 0o600) << 16
            with zipfile.ZipFile(
                out_of_scope_receipt_zip, "w", compression=zipfile.ZIP_STORED
            ) as archive:
                archive.writestr(
                    out_of_scope_info,
                    json.dumps(
                        out_of_scope_receipt,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode(),
                )
            out_of_scope_receipt_check = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-",
                    str(out_of_scope_receipt_zip),
                    out_of_scope_receipt_name,
                    "401",
                    "2",
                    "out-of-scope",
                    str(output),
                ],
                input=blocks[0],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                out_of_scope_receipt_check.returncode,
                0,
                out_of_scope_receipt_check.stderr,
            )
            out_of_scope_env = {
                **environment,
                "ROUTE_FAMILY": "out-of-scope",
                "CLASSIFIER_DIGEST": out_of_scope_manifest["digest"],
                "ROUTE_FILES_SHA256": out_of_scope_receipt[
                    "route_files_sha256"
                ],
            }
            out_of_scope_proof = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-",
                    out_of_scope_encoded,
                    str(output),
                    "out-of-scope",
                ],
                input=blocks[2],
                text=True,
                capture_output=True,
                check=False,
                env=out_of_scope_env,
            )
            self.assertEqual(
                out_of_scope_proof.returncode, 0, out_of_scope_proof.stderr
            )
            self.assertIn(
                "route_authenticated=true", output.read_text(encoding="ascii")
            )
            candidate_manifest = classify(
                sorted(CANDIDATE_PACKAGING_FILES),
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            candidate_encoded = base64.b64encode(
                json.dumps(
                    candidate_manifest,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).decode("ascii")
            candidate_receipt = {
                **receipt,
                "route_family": "candidate-packaging",
                "classifier_digest": candidate_manifest["digest"],
                "route_files_sha256": hashlib.sha256(
                    json.dumps(
                        sorted(candidate_manifest["files"]), separators=(",", ":")
                    ).encode()
                ).hexdigest(),
            }
            candidate_receipt_name = (
                f"platform-recovery-bootstrap-skip-candidate-packaging-"
                f"{self.TARGET_SHA}-77-3-401-2.json"
            )
            candidate_receipt_zip = root / "candidate-receipt.zip"
            candidate_info = zipfile.ZipInfo(candidate_receipt_name)
            candidate_info.create_system = 3
            candidate_info.external_attr = (stat.S_IFREG | 0o600) << 16
            with zipfile.ZipFile(
                candidate_receipt_zip, "w", compression=zipfile.ZIP_STORED
            ) as archive:
                archive.writestr(
                    candidate_info,
                    json.dumps(
                        candidate_receipt,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode(),
                )
            candidate_receipt_check = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-",
                    str(candidate_receipt_zip),
                    candidate_receipt_name,
                    "401",
                    "2",
                    "candidate-packaging",
                    str(output),
                ],
                input=blocks[0],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                candidate_receipt_check.returncode,
                0,
                candidate_receipt_check.stderr,
            )
            candidate_env = {
                **environment,
                "ROUTE_FAMILY": "candidate-packaging",
                "CLASSIFIER_DIGEST": candidate_manifest["digest"],
                "ROUTE_FILES_SHA256": candidate_receipt["route_files_sha256"],
            }
            candidate_proof = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-",
                    candidate_encoded,
                    str(output),
                    "candidate-packaging",
                ],
                input=blocks[2],
                cwd=root,
                text=True,
                capture_output=True,
                check=False,
                env=candidate_env,
            )
            self.assertEqual(candidate_proof.returncode, 0, candidate_proof.stderr)
            self.assertIn("route_authenticated=true", output.read_text(encoding="ascii"))

            former_recovery_paths = [
                ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
                "platform/docs/CURRENT.md",
                "platform/docs/release-state-machine.md",
                "platform/docs/test-suite-governance.md",
                "platform/tests/test_platform_ci_classifier.py",
                "platform/tests/test_platform_host_tools_bundle.py",
                "platform/tests/test_platform_live_qa_runtime_install.py",
                "platform/tests/test_platform_release_recovery_boundaries.py",
                "platform/tools/platform_ci_classifier.py",
                "platform/tools/platform_release_rollback.sh",
            ]
            former_recovery_manifest = classify(
                former_recovery_paths,
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            self.assertTrue(_is_recovery_bootstrap_only(former_recovery_paths))
            self.assertFalse(_is_host_tools_c_bootstrap_only(former_recovery_paths))
            self.assertEqual(
                former_recovery_manifest["reason"], RECOVERY_BOOTSTRAP_REASON
            )
            self.assertEqual(
                former_recovery_manifest["files"], sorted(former_recovery_paths)
            )
            self.assertFalse(former_recovery_manifest["deployable"])
            self.assertFalse(former_recovery_manifest["fallback"])

            triggerless_recovery_paths = [
                "platform/tools/platform_deploy_baseline.py",
                "platform/tests/test_platform_workflow_provenance.py",
                ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
            ]
            historical_incremental = classify(
                [triggerless_recovery_paths[-1]],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            self.assertEqual(
                historical_incremental["reason"], RECOVERY_BOOTSTRAP_REASON
            )
            triggerless_recovery = classify_cumulative_baseline(
                historical_incremental,
                triggerless_recovery_paths,
                expected_target_sha=self.TARGET_SHA,
            )
            self.assertTrue(triggerless_recovery["no_op"])
            self.assertEqual(
                triggerless_recovery["manifest"]["reason"],
                RECOVERY_BOOTSTRAP_REASON,
            )
            self.assertEqual(
                validate_cumulative_reconcile_route(triggerless_recovery),
                {"no_op": True, "runtime_required": False},
            )

            c19_source_paths = [
                ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
                "platform/docs/CURRENT.md",
                "platform/docs/adr/production-host-tools-provisioning.md",
                "platform/docs/release-state-machine.md",
                "platform/docs/test-suite-governance.md",
                "platform/tests/test_platform_ci_classifier.py",
                "platform/tests/test_platform_host_tools_bundle.py",
                "platform/tests/test_platform_live_qa_runtime_install.py",
                "platform/tests/test_platform_release_recovery_boundaries.py",
                "platform/tools/platform_ci_classifier.py",
                "platform/tools/platform_host_tools_pin.py",
                "platform/tools/platform_live_qa_runtime_install.py",
                "platform/tools/platform_release_rollback.sh",
                HOST_TOOLS_C_LOCK_COMPANION_PATH,
            ]
            c19_manifest = classify(
                c19_source_paths,
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            self.assertEqual(c19_manifest["files"], sorted(c19_source_paths))
            self.assertTrue(_is_host_tools_c_bootstrap_only(c19_source_paths))
            self.assertEqual(c19_manifest["reason"], CANDIDATE_PACKAGING_REASON)
            self.assertEqual(c19_manifest["expected_gates"], list(FULL_GATE_IDS))
            self.assertFalse(c19_manifest["fallback"])
            self.assertFalse(c19_manifest["runtime_sensitive"])
            self.assertFalse(c19_manifest["deployable"])
            c19_cumulative = classify_cumulative_baseline(
                c19_manifest,
                c19_source_paths,
                expected_target_sha=self.TARGET_SHA,
            )
            self.assertEqual(
                validate_cumulative_reconcile_route(c19_cumulative),
                {"no_op": True, "runtime_required": False},
            )
            c19_archive = self._write_production_classifier_archive(
                root, c19_manifest
            )
            accepted_c19 = validate_production_classifier_manifest(
                c19_archive,
                target_sha=self.TARGET_SHA,
                require_candidate_packaging=True,
            )
            self.assertEqual(accepted_c19, c19_manifest)
            c19_encoded = base64.b64encode(
                json.dumps(
                    c19_manifest, sort_keys=True, separators=(",", ":")
                ).encode("ascii")
            ).decode("ascii")
            c19_environment = {
                **environment,
                "ROUTE_FAMILY": "candidate-packaging",
                "CLASSIFIER_DIGEST": c19_manifest["digest"],
                "ROUTE_FILES_SHA256": hashlib.sha256(
                    json.dumps(
                        sorted(c19_manifest["files"]), separators=(",", ":")
                    ).encode("utf-8")
                ).hexdigest(),
            }
            c19_proof = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-",
                    c19_encoded,
                    str(output),
                    "candidate-packaging",
                ],
                input=blocks[2],
                cwd=root,
                text=True,
                capture_output=True,
                check=False,
                env=c19_environment,
            )
            self.assertEqual(c19_proof.returncode, 0, c19_proof.stderr)
            self.assertIn("route_authenticated=true", output.read_text(encoding="ascii"))

            for invalid_paths in (
                ["platform/tools/platform_live_qa_runtime_install.py"],
                [".github/workflows/platform-production-recovery-bootstrap-publish.yml"],
                [
                    "platform/tools/platform_live_qa_runtime_install.py",
                    "platform/tools/platform_release_rollback.sh",
                    "platform/tools/platform_live_qa_guard.py",
                ],
            ):
                invalid_manifest = classify(
                    invalid_paths,
                    event="push",
                    target_sha=self.TARGET_SHA,
                    branch="dev",
                )
                invalid_encoded = base64.b64encode(
                    json.dumps(
                        invalid_manifest, sort_keys=True, separators=(",", ":")
                    ).encode("ascii")
                ).decode("ascii")
                invalid_environment = {
                    **c19_environment,
                    "CLASSIFIER_DIGEST": invalid_manifest["digest"],
                    "ROUTE_FILES_SHA256": hashlib.sha256(
                        json.dumps(
                            sorted(invalid_manifest["files"]), separators=(",", ":")
                        ).encode("utf-8")
                    ).hexdigest(),
                }
                rejected_route = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-",
                        invalid_encoded,
                        str(output),
                        "candidate-packaging",
                    ],
                    input=blocks[2],
                    cwd=root,
                    text=True,
                    capture_output=True,
                    check=False,
                    env=invalid_environment,
                )
                self.assertNotEqual(rejected_route.returncode, 0)

            noncanonical_manifest = dict(c19_manifest)
            noncanonical_manifest["files"] = [
                *c19_manifest["files"], c19_manifest["files"][0]
            ]
            noncanonical_manifest["digest"] = manifest_digest(noncanonical_manifest)
            noncanonical_encoded = base64.b64encode(
                json.dumps(
                    noncanonical_manifest, sort_keys=True, separators=(",", ":")
                ).encode("ascii")
            ).decode("ascii")
            noncanonical_environment = {
                **c19_environment,
                "CLASSIFIER_DIGEST": noncanonical_manifest["digest"],
                "ROUTE_FILES_SHA256": hashlib.sha256(
                    json.dumps(
                        sorted(noncanonical_manifest["files"]), separators=(",", ":")
                    ).encode("utf-8")
                ).hexdigest(),
            }
            noncanonical_proof = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-",
                    noncanonical_encoded,
                    str(output),
                    "candidate-packaging",
                ],
                input=blocks[2],
                cwd=root,
                text=True,
                capture_output=True,
                check=False,
                env=noncanonical_environment,
            )
            self.assertNotEqual(noncanonical_proof.returncode, 0)
            self.assertIn("--require-out-of-scope", RECOVERY_PUBLISH_WORKFLOW.read_text(encoding="utf-8"))
            bad_docs_digest = subprocess.run(
                [sys.executable, "-I", "-", docs_encoded, str(output), "docs-only"],
                input=blocks[2], text=True, capture_output=True, check=False,
                env={**docs_env, "CLASSIFIER_DIGEST": "0" * 64},
            )
            self.assertNotEqual(bad_docs_digest.returncode, 0)
            bad_docs_files = subprocess.run(
                [sys.executable, "-I", "-", docs_encoded, str(output), "docs-only"],
                input=blocks[2], text=True, capture_output=True, check=False,
                env={**docs_env, "ROUTE_FILES_SHA256": "0" * 64},
            )
            self.assertNotEqual(bad_docs_files.returncode, 0)
            mixed_manifest = classify(
                ["platform/docs/operations-runbook.md", "platform/tools/runtime.py"],
                event="push",
                target_sha=self.TARGET_SHA,
                branch="dev",
            )
            mixed_encoded = base64.b64encode(
                json.dumps(mixed_manifest, sort_keys=True, separators=(",", ":")).encode()
            ).decode("ascii")
            self.assertNotEqual(
                subprocess.run(
                    [sys.executable, "-I", "-", mixed_encoded, str(output), "docs-only"],
                    input=blocks[2], text=True, capture_output=True, check=False, env=docs_env,
                ).returncode,
                0,
            )

            parent_run = {
                "id": 77,
                "run_attempt": 3,
                "head_sha": self.TARGET_SHA,
                "head_branch": "dev",
                "event": "push",
                "status": "completed",
                "conclusion": "success",
                "name": "Platform security and build",
                "path": ".github/workflows/platform-security.yml",
                "repository": {"id": 11223344, "full_name": "StrayForest/old_sparky"},
            }
            parent_job = {
                "id": 900,
                "name": "Verification contract",
                "run_id": 77,
                "run_attempt": 3,
                "head_sha": self.TARGET_SHA,
                "status": "completed",
                "conclusion": "success",
            }
            parent_artifact = {
                "id": 901,
                "name": "platform-ci-route-77-3",
                "expired": False,
                "digest": "sha256:" + "d" * 64,
                "workflow_run": {
                    "id": 77,
                    "head_sha": self.TARGET_SHA,
                    "repository_id": 11223344,
                    "head_repository_id": 11223344,
                },
            }
            (root / "route-security-run.json").write_text(json.dumps(parent_run))
            (root / "route-security-jobs.json").write_text(json.dumps({"total_count": 1, "jobs": [parent_job]}))
            (root / "route-security-artifacts.json").write_text(json.dumps({"total_count": 1, "artifacts": [parent_artifact]}))
            parent_check = subprocess.run(
                [sys.executable, "-I", "-", str(root), str(output), "StrayForest/old_sparky", "77", "3", self.TARGET_SHA],
                input=blocks[1], text=True, capture_output=True, check=False,
            )
            self.assertEqual(parent_check.returncode, 0, parent_check.stderr)
            self.assertIn("route_artifact_id=901", output.read_text(encoding="ascii"))
            parent_artifact["name"] = "platform-ci-route-77-4"
            (root / "route-security-artifacts.json").write_text(json.dumps({"total_count": 1, "artifacts": [parent_artifact]}))
            parent_name_rejected = subprocess.run(
                [sys.executable, "-I", "-", str(root), str(output), "StrayForest/old_sparky", "77", "3", self.TARGET_SHA],
                input=blocks[1], text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(parent_name_rejected.returncode, 0)
            parent_artifact["name"] = "platform-ci-route-77-3"
            (root / "route-security-artifacts.json").write_text(json.dumps({"total_count": 1, "artifacts": [parent_artifact]}))
            parent_run["run_attempt"] = 4
            (root / "route-security-run.json").write_text(json.dumps(parent_run))
            parent_api_attempt_rejected = subprocess.run(
                [sys.executable, "-I", "-", str(root), str(output), "StrayForest/old_sparky", "77", "3", self.TARGET_SHA],
                input=blocks[1], text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(parent_api_attempt_rejected.returncode, 0)
            parent_run["run_attempt"] = 3
            (root / "route-security-run.json").write_text(json.dumps(parent_run))
            parent_artifact["workflow_run"]["repository_id"] = 11223345
            (root / "route-security-artifacts.json").write_text(json.dumps({"total_count": 1, "artifacts": [parent_artifact]}))
            parent_repo_rejected = subprocess.run(
                [sys.executable, "-I", "-", str(root), str(output), "StrayForest/old_sparky", "77", "3", self.TARGET_SHA],
                input=blocks[1], text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(parent_repo_rejected.returncode, 0)
            parent_artifact["workflow_run"]["repository_id"] = 11223344
            (root / "route-security-artifacts.json").write_text(json.dumps({"total_count": 1, "artifacts": [parent_artifact]}))
            parent_artifact["workflow_run"]["run_attempt"] = 4
            (root / "route-security-artifacts.json").write_text(json.dumps({"total_count": 1, "artifacts": [parent_artifact]}))
            parent_attempt_rejected = subprocess.run(
                [sys.executable, "-I", "-", str(root), str(output), "StrayForest/old_sparky", "77", "3", self.TARGET_SHA],
                input=blocks[1], text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(parent_attempt_rejected.returncode, 0)
            del parent_artifact["workflow_run"]["run_attempt"]
            (root / "route-security-artifacts.json").write_text(json.dumps({"total_count": 1, "artifacts": [parent_artifact]}))
            parent_run["conclusion"] = "failure"
            (root / "route-security-run.json").write_text(json.dumps(parent_run))
            parent_rejected = subprocess.run(
                [sys.executable, "-I", "-", str(root), str(output), "StrayForest/old_sparky", "77", "3", self.TARGET_SHA],
                input=blocks[1], text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(parent_rejected.returncode, 0)
            parent_run["conclusion"] = "success"
            parent_run["head_sha"] = "c" * 40
            (root / "route-security-run.json").write_text(json.dumps(parent_run))
            misbound = subprocess.run(
                [sys.executable, "-I", "-", str(root), str(output), "StrayForest/old_sparky", "77", "3", self.TARGET_SHA],
                input=blocks[1], text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(misbound.returncode, 0)


if __name__ == "__main__":
    unittest.main()
