#!/usr/bin/env python3
"""Verify that repository verification ownership has not drifted."""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
from typing import Iterable

import yaml

try:
    from tools.platform_test_catalog import (
        BACKEND_CONTOURS,
        BACKEND_AGGREGATE,
        CONTOUR_TIMEOUT_SECONDS,
        VERIFICATION_CONTOUR,
        CONTOUR_METADATA,
        EXPECTED_SNAPSHOT,
        catalog_issues,
        cases_for_contour,
        discover_test_cases,
        registry_payload as backend_registry_payload,
    )
    from tools.platform_test_runner import TEST_ENV_CONTOURS
    from tools.platform_load import load_profiles
    from tools.platform_ci_classifier import (
        DOCS_ONLY_GATE_IDS,
        FULL_GATE_IDS,
        OUT_OF_SCOPE_GATE_IDS,
    )
    from tools.platform_migration_support import MIGRATION_SUBPROCESS_TIMEOUT_SECONDS
    from tools.platform_verify import (
        CI_GATE_IDS,
        DETERMINISTIC_GATE_IDS,
        GATES_BY_ID,
        _backend_command,
        _backend_contour_command,
        _verification_contract_commands,
    )
except ModuleNotFoundError:  # Direct execution from platform/tools.
    from platform_test_catalog import (
        BACKEND_CONTOURS,
        BACKEND_AGGREGATE,
        CONTOUR_TIMEOUT_SECONDS,
        VERIFICATION_CONTOUR,
        CONTOUR_METADATA,
        EXPECTED_SNAPSHOT,
        catalog_issues,
        cases_for_contour,
        discover_test_cases,
        registry_payload as backend_registry_payload,
    )
    from platform_test_runner import TEST_ENV_CONTOURS
    from platform_load import load_profiles
    from platform_ci_classifier import (
        DOCS_ONLY_GATE_IDS,
        FULL_GATE_IDS,
        OUT_OF_SCOPE_GATE_IDS,
    )
    from platform_migration_support import MIGRATION_SUBPROCESS_TIMEOUT_SECONDS
    from platform_verify import (
        CI_GATE_IDS,
        DETERMINISTIC_GATE_IDS,
        GATES_BY_ID,
        _backend_command,
        _backend_contour_command,
        _verification_contract_commands,
    )


REPO_ROOT = Path(__file__).resolve().parents[2]
PLATFORM_ROOT = REPO_ROOT / "platform"
WORKFLOW_ROOT = REPO_ROOT / ".github" / "workflows"
MAX_WORKFLOW_YAML_BYTES = 500_000
COMPOSITE_ACTION_ROOT = REPO_ROOT / ".github" / "actions"
SECURITY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "platform-security.yml"
GOVERNANCE_DOC = PLATFORM_ROOT / "docs" / "test-suite-governance.md"
CI_REQUIREMENTS_INPUT = PLATFORM_ROOT / "requirements-ci.in"
CI_REQUIREMENTS_LOCK = PLATFORM_ROOT / "requirements-ci.lock.txt"
CI_REQUIREMENTS_LOCKER = PLATFORM_ROOT / "requirements-ci-locker.lock.txt"
CI_REQUIREMENTS_METADATA = PLATFORM_ROOT / "requirements-ci.lock.meta.json"
CI_INSTALLER = PLATFORM_ROOT / "tools" / "platform_install_ci_python.sh"
CI_LOCK_GENERATOR = PLATFORM_ROOT / "tools" / "platform_generate_ci_lock.sh"
CI_PIP_ENV = PLATFORM_ROOT / "tools" / "platform_ci_pip_env.sh"
WEB_PACKAGE = PLATFORM_ROOT / "apps" / "platform_web" / "package.json"
WEB_PLAYWRIGHT_CONFIG = PLATFORM_ROOT / "apps" / "platform_web" / "playwright.config.ts"
WEB_IMAGE_INVENTORY_CONFIG = (
    PLATFORM_ROOT / "apps" / "platform_web" / "playwright.image-inventory.config.ts"
)
WEB_IMAGE_INVENTORY_SPEC = (
    PLATFORM_ROOT
    / "apps"
    / "platform_web"
    / "tests/image-inventory/live-image-inventory.spec.ts"
)
WEB_PARTICIPANT_CONFIG = PLATFORM_ROOT / "apps" / "platform_web" / "playwright.participant.config.ts"
WEB_SOURCE_CONTRACT_CONFIG = PLATFORM_ROOT / "apps" / "platform_web" / "playwright.source-contract.config.ts"
WEB_HERMETIC_RUNNER = PLATFORM_ROOT / "tools" / "platform_web_hermetic.sh"
TEST_RUNNER = PLATFORM_ROOT / "tools" / "platform_test_runner.py"
LEGACY_MANIFEST = PLATFORM_ROOT / "tests" / "test-suite-manifest.json"
EXTERNAL_LOAD_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "platform-production-external-load.yml"
CLASSIFIER_TOOL = PLATFORM_ROOT / "tools" / "platform_ci_classifier.py"
AUTO_DEPLOY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "platform-production-autodeploy.yml"
PRODUCTION_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "platform-production-deploy.yml"
CANDIDATE_HOST_TOOLS_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "platform-host-tools-candidate.yml"

DIRECT_CANONICAL_COMMANDS = (
    "platform_run_tests.sh",
    "platform_migration_scenario.py",
    "platform_docs_check.py",
    "platform_secret_scan.py",
    "ruff check",
    "pip_audit",
    "bandit",
    "npm audit",
    "npm run typecheck",
    "npm run lint",
    "npm run build",
    "npm run test:hermetic",
)
FORBIDDEN_EXCLUSION_MARKERS = (
    "grep -v",
    "grep -E -v",
    "--grep-invert",
    "testPathIgnorePatterns",
)
GOVERNANCE_TABLE_ID_RE = re.compile(r"^\|\s*`([^`]+)`\s*\|")

# The repository currently consumes only first-party actions from the official
# ``actions`` organization.  Keep this allowlist explicit so a new remote
# action cannot be introduced alongside a pinned but unreviewed fork.
ALLOWED_ACTION_OWNERS = frozenset({"actions"})
_ACTION_USE_RE = re.compile(
    r"^\s*(?:-\s*)?uses:\s*(?P<value>[^\s#]+)",
)
_REMOTE_ACTION_RE = re.compile(
    r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repository>[A-Za-z0-9_.-]+)"
    r"(?:/(?P<path>[^@\s]+))?@(?P<ref>[^@\s]+)$",
)
_FULL_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SETUP_PYTHON_USE_RE = re.compile(
    r"^\s*(?:-\s+)?uses:\s*actions/setup-python@",
    re.MULTILINE,
)


def _action_definition_paths() -> tuple[Path, ...]:
    """Return every workflow and composite-action YAML definition."""

    paths: set[Path] = set()
    for root in (WORKFLOW_ROOT, COMPOSITE_ACTION_ROOT):
        if not root.is_dir():
            continue
        paths.update(
            path
            for path in root.rglob("*")
            if path.is_file() and path.suffix.lower() in {".yml", ".yaml"}
        )
    return tuple(sorted(paths))


def action_pin_issues(
    paths: Iterable[Path] | None = None,
) -> list[str]:
    """Fail closed when a remote action is mutable or outside the allowlist.

    Local ``./`` actions intentionally remain path references.  Every remote
    action, including reusable workflow references, must use an exact
    lower-case 40-character commit SHA and an approved owner.
    """

    selected = _action_definition_paths() if paths is None else tuple(paths)
    issues: list[str] = []
    for path in selected:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            issues.append(f"{path}: cannot read action definition: {exc}")
            continue
        try:
            display_path = path.relative_to(REPO_ROOT)
        except ValueError:
            display_path = path
        for line_number, line in enumerate(lines, start=1):
            if line.lstrip().startswith("#"):
                continue
            match = _ACTION_USE_RE.match(line)
            if match is None:
                continue
            value = match.group("value").strip("'\"")
            if value.startswith("./"):
                continue
            remote = _REMOTE_ACTION_RE.fullmatch(value)
            location = f"{display_path}:{line_number}"
            if remote is None:
                issues.append(
                    f"{location}: remote action {value!r} must be owner/repository@40-char-commit-sha"
                )
                continue
            owner = remote.group("owner")
            if owner not in ALLOWED_ACTION_OWNERS:
                issues.append(
                    f"{location}: action owner {owner!r} is not approved; "
                    f"allowed owners: {', '.join(sorted(ALLOWED_ACTION_OWNERS))}"
                )
            ref = remote.group("ref")
            if _FULL_COMMIT_SHA_RE.fullmatch(ref) is None:
                issues.append(
                    f"{location}: remote action ref must be a lower-case 40-character commit SHA"
                )
    return issues


def _runner_main_has_environment_guard(source: str) -> bool:
    """Check the executable AST, rather than a comment/string marker."""

    try:
        tree = ast.parse(source, filename=str(TEST_RUNNER))
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name != "main":
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            if not isinstance(call.func, ast.Name) or call.func.id != "_require_test_environment":
                continue
            if len(call.args) != 1 or call.keywords:
                continue
            argument = call.args[0]
            if (
                isinstance(argument, ast.Attribute)
                and isinstance(argument.value, ast.Name)
                and argument.value.id == "args"
                and argument.attr == "contour"
            ):
                return True
    return False


def _workflow_yaml_paths(workflow_root: Path | None = None) -> list[Path]:
    root = WORKFLOW_ROOT if workflow_root is None else workflow_root
    return sorted(
        (
            path
            for path in root.iterdir()
            if path.suffix.lower() in {".yml", ".yaml"}
        ),
        key=lambda path: path.name,
    )


def workflow_yaml_size_issues(workflow_root: Path | None = None) -> list[str]:
    """Reject workflow YAML above GitHub's raw-byte limit before parsing it."""

    root = WORKFLOW_ROOT if workflow_root is None else workflow_root
    try:
        paths = _workflow_yaml_paths(root)
    except OSError:
        return [".github/workflows YAML files cannot be safely enumerated"]

    issues: list[str] = []
    for path in paths:
        try:
            label = path.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            label = path.name

        descriptor: int | None = None
        try:
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode):
                issues.append(f"{label} workflow YAML is not a regular file")
                continue

            flags = os.O_RDONLY
            flags |= getattr(os, "O_CLOEXEC", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            flags |= getattr(os, "O_NONBLOCK", 0)
            descriptor = os.open(path, flags)
            opened = os.fstat(descriptor)
            current_path = path.lstat()
            before_identity = (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            opened_identity = (
                opened.st_dev,
                opened.st_ino,
                opened.st_size,
                opened.st_mtime_ns,
                opened.st_ctime_ns,
            )
            current_identity = (
                current_path.st_dev,
                current_path.st_ino,
                current_path.st_size,
                current_path.st_mtime_ns,
                current_path.st_ctime_ns,
            )
            if (
                not stat.S_ISREG(opened.st_mode)
                or before_identity != opened_identity
                or opened_identity != current_identity
            ):
                issues.append(f"{label} workflow YAML changed during byte-size inspection")
                continue
            if opened.st_size > MAX_WORKFLOW_YAML_BYTES:
                issues.append(
                    f"{label} workflow YAML is {opened.st_size} raw bytes; "
                    f"maximum is {MAX_WORKFLOW_YAML_BYTES}"
                )
        except OSError:
            issues.append(f"{label} workflow YAML cannot be safely inspected")
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    issues.append(f"{label} workflow YAML cannot be safely inspected")
    return issues


def _workflow_texts() -> Iterable[tuple[Path, str]]:
    for path in _workflow_yaml_paths():
        yield path, path.read_text(encoding="utf-8")


def workflow_level_permission_issues() -> list[str]:
    """Reject broad write permissions inherited by every job in a workflow."""

    issues: list[str] = []
    permission_line = re.compile(
        r"^  (?P<permission>[A-Za-z0-9_-]+):\s*(?P<value>write)\s*$",
        re.MULTILINE,
    )
    for path, text in _workflow_texts():
        match = re.search(
            r"^permissions:\n(?P<body>(?:^  [^\n]+\n?)*)",
            text,
            re.MULTILINE,
        )
        if match is None:
            continue
        for permission in permission_line.finditer(match.group("body")):
            issues.append(
                f"{path.relative_to(REPO_ROOT)} workflow-level "
                f"permission {permission.group('permission')}: write is too broad; "
                "scope it to the writing job"
            )
    return issues


def source_bound_backup_dispatch_issues(workflow_text: str) -> list[str]:
    """Require backup proof, readiness, and source revalidation to gate one child POST."""

    issues: list[str] = []
    guard_name = "Verify exact source-bound restore-verified backup"
    recheck_name = "Revalidate exact successful source-bound backup"
    dispatch_name = "Dispatch production deployment or baseline reconciliation"
    try:
        document = yaml.safe_load(workflow_text)
    except yaml.YAMLError:
        return ["auto-deploy workflow YAML must parse for backup dispatch validation"]
    if not isinstance(document, dict) or not isinstance(document.get("jobs"), dict):
        return ["auto-deploy workflow must have a jobs mapping"]
    step_rows: list[tuple[str, str, dict[str, object]]] = []
    all_run_text: list[str] = []
    for job_name, job in document["jobs"].items():
        if not isinstance(job, dict) or not isinstance(job.get("steps"), list):
            continue
        for step in job["steps"]:
            if not isinstance(step, dict):
                continue
            name = step.get("name")
            if isinstance(name, str):
                step_rows.append((str(job_name), name, step))
            run = step.get("run")
            if isinstance(run, str):
                all_run_text.append(run)
    guards = [(job_name, step) for job_name, name, step in step_rows if name == guard_name]
    rechecks = [(job_name, step) for job_name, name, step in step_rows if name == recheck_name]
    dispatches = [(job_name, step) for job_name, name, step in step_rows if name == dispatch_name]
    if len(guards) != 1:
        return ["auto-deploy must contain exactly one source-bound backup proof step"]
    if len(dispatches) != 1:
        return ["auto-deploy must contain exactly one production dispatch step"]
    if len(rechecks) != 1:
        return ["auto-deploy must revalidate the successful source-bound backup before dispatch"]
    guard_job, guard = guards[0]
    recheck_job, recheck = rechecks[0]
    dispatch_job, dispatch = dispatches[0]
    jobs = document["jobs"]
    source_job_config = jobs.get("dispatch")
    backup_job_config = jobs.get(guard_job)
    final_job_config = jobs.get(dispatch_job)
    if guard_job != "backup-proof":
        issues.append("source-bound backup proof must run in the parallel backup-proof job")
    if dispatch_job != "dispatch-production" or recheck_job != dispatch_job:
        issues.append("final backup proof and production dispatch must share the source-revalidating child job")
    if (
        not isinstance(source_job_config, dict)
        or not isinstance(backup_job_config, dict)
        or not isinstance(final_job_config, dict)
    ):
        return issues + ["auto-deploy backup and dispatch jobs must be valid mappings"]
    backup_needs = _workflow_job_needs(_workflow_job_block(workflow_text, "backup-proof"))
    final_needs = _workflow_job_needs(_workflow_job_block(workflow_text, "dispatch-production"))
    if backup_needs != {"dispatch"}:
        issues.append("parallel backup proof must depend only on exact source and route preparation")
    host_needs = _workflow_job_needs(_workflow_job_block(workflow_text, "host-readiness"))
    if host_needs != {"dispatch"}:
        issues.append("host readiness must run independently from the parallel backup proof")
    if "host-readiness" not in final_needs:
        issues.append("production child dispatch must wait for host generation readiness")
    if "backup-proof" not in final_needs:
        issues.append("production child dispatch must wait for the parallel source-bound backup proof")
    if "dispatch" not in final_needs:
        issues.append("production child dispatch must wait for exact source and route preparation")
    if final_needs != {"dispatch", "backup-proof", "host-readiness"}:
        issues.append("production child dispatch must depend only on the three exact parallel proof jobs")
    backup_if = str(backup_job_config.get("if", ""))
    if (
        "needs.dispatch.result == 'success'" not in backup_if
        or "needs.dispatch.outputs.deploy == 'true'" not in backup_if
    ):
        issues.append("parallel backup proof must require successful deploy-route preparation")
    backup_permissions = backup_job_config.get("permissions", {})
    if (
        backup_permissions != {"actions": "read", "contents": "read", "statuses": "read"}
        or "continue-on-error" in backup_job_config
        or "environment" in backup_job_config
    ):
        issues.append("parallel backup proof must use read-only GitHub permissions")
    backup_checkouts = [
        step for step in backup_job_config.get("steps", [])
        if isinstance(step, dict)
        and step.get("name") == "Checkout exact source for source-bound backup verification"
    ]
    if len(backup_checkouts) != 1:
        issues.append("parallel backup proof must check out the exact Security source")
    else:
        checkout = backup_checkouts[0]
        if (
            checkout.get("uses") != "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803"
            or checkout.get("with") != {
                "ref": "${{ github.event.workflow_run.head_sha }}",
                "fetch-depth": 1,
                "persist-credentials": False,
            }
        ):
            issues.append("parallel backup proof checkout must bind to the exact Security source without persisted credentials")
    final_if = str(final_job_config.get("if", ""))
    if (
        "needs.dispatch.result == 'success'" not in final_if
        or "needs.dispatch.outputs.deploy == 'true'" not in final_if
        or "needs.backup-proof.result == 'success'" not in final_if
        or "needs.host-readiness.result == 'success'" not in final_if
    ):
        issues.append("production dispatch job must require source eligibility, backup proof, and exact host readiness")
    concurrency = document.get("concurrency")
    if (
        not isinstance(concurrency, dict)
        or concurrency.get("cancel-in-progress") is not False
        or "workflow_run.id" not in str(concurrency.get("group", ""))
        or "workflow_run.run_attempt" not in str(concurrency.get("group", ""))
    ):
        issues.append("auto-deploy coordination must be source-run scoped and non-cancelling")
    guard_keys = {"name", "if", "shell", "env", "run"}
    if set(guard) != guard_keys:
        issues.append("source-bound backup proof step must not add bypass or error-masking keys")
    expected_guard_if = "${{ needs.dispatch.outputs.backup_required != 'false' }}"
    if guard.get("if") != expected_guard_if:
        issues.append("initial backup proof must run for every route except the exact validated backup exemption")
    exemption_steps = [
        step for step in backup_job_config.get("steps", [])
        if isinstance(step, dict) and step.get("name") == "Confirm exact no-backup exemption"
    ]
    if len(exemption_steps) != 1:
        issues.append("parallel backup job must explicitly confirm the closed no-backup exemption")
    else:
        exemption = exemption_steps[0]
        exemption_env = {
            "BACKUP_REQUIRED": "${{ needs.dispatch.outputs.backup_required }}",
            "NO_BACKUP_NOOP_ONLY": "${{ needs.dispatch.outputs.no_backup_noop_only }}",
            "DISPATCH_MODE": "${{ needs.dispatch.outputs.mode }}",
            "ROUTE_CLASS": "${{ needs.dispatch.outputs.route_class }}",
            "ROUTE_DEPLOYABLE": "${{ needs.dispatch.outputs.route_deployable }}",
            "ROUTE_RECOVERY_BOOTSTRAP_ONLY": "${{ needs.dispatch.outputs.route_recovery_bootstrap_only }}",
            "ROUTE_CANDIDATE_PACKAGING_ONLY": "${{ needs.dispatch.outputs.route_candidate_packaging_only }}",
            "ROUTE_DOCS_ONLY": "${{ needs.dispatch.outputs.route_docs_only }}",
            "ROUTE_STORAGE_OPERATIONS_ONLY": "${{ needs.dispatch.outputs.route_storage_operations_only }}",
            "ROUTE_OUT_OF_SCOPE_ONLY": "${{ needs.dispatch.outputs.route_out_of_scope_only }}",
            "ROUTE_FALLBACK": "${{ needs.dispatch.outputs.route_fallback }}",
        }
        exemption_run = str(exemption.get("run", ""))
        if (
            set(exemption) != {"name", "if", "shell", "env", "run"}
            or exemption.get("if") != "${{ needs.dispatch.outputs.backup_required == 'false' }}"
            or exemption.get("shell") != "bash"
            or exemption.get("env") != exemption_env
            or "set -euo pipefail" not in exemption_run
            or '"$BACKUP_REQUIRED" == "false"' not in exemption_run
            or '"$NO_BACKUP_NOOP_ONLY" == "true"' not in exemption_run
            or '"$DISPATCH_MODE" == "baseline-reconcile"' not in exemption_run
            or '"$ROUTE_CLASS" == "docs-only"' not in exemption_run
            or '"$ROUTE_DEPLOYABLE" == "false"' not in exemption_run
            or '"$ROUTE_RECOVERY_BOOTSTRAP_ONLY" == "false"' not in exemption_run
            or '"$ROUTE_CANDIDATE_PACKAGING_ONLY" == "false"' not in exemption_run
            or '"$ROUTE_DOCS_ONLY" == "true"' not in exemption_run
            or '"$ROUTE_STORAGE_OPERATIONS_ONLY" == "false"' not in exemption_run
            or '"$ROUTE_OUT_OF_SCOPE_ONLY" == "false"' not in exemption_run
            or '"$ROUTE_FALLBACK" == "false"' not in exemption_run
            or "Exact closed docs-only no-backup exemption confirmed." not in exemption_run
        ):
            issues.append("no-backup branch must confirm only the exact closed docs-only exemption")
    dispatch_outputs = source_job_config.get("outputs", {})
    if (
        not isinstance(dispatch_outputs, dict)
        or dispatch_outputs.get("backup_required") != "${{ steps.gate.outputs.backup_required }}"
        or dispatch_outputs.get("no_backup_noop_only") != "${{ steps.gate.outputs.no_backup_noop_only }}"
    ):
        issues.append("dispatch job must expose both validated backup policy outputs")
    expected_dispatch_permissions = {
        "actions": "write",
        "contents": "read",
        "statuses": "read",
    }
    if source_job_config.get("permissions") != expected_dispatch_permissions:
        issues.append("source dispatch must have only the exact workflow-dispatch and provenance permissions")
    source_dispatch_steps = source_job_config.get("steps")
    if not isinstance(source_dispatch_steps, list):
        issues.append("source dispatch must define an ordered step list")
        source_dispatch_steps = []
    expected_env = {
        "GH_TOKEN": "${{ github.token }}",
        "GITHUB_REPOSITORY": "${{ github.repository }}",
        "GITHUB_API_URL": "${{ github.api_url }}",
        "SOURCE_SECURITY_RUN_ID": "${{ github.event.workflow_run.id }}",
        "SOURCE_SECURITY_RUN_ATTEMPT": "${{ github.event.workflow_run.run_attempt }}",
        "TARGET_SHA": "${{ github.event.workflow_run.head_sha }}",
        "BACKUP_GUARD_TOOL": "${{ github.workspace }}/platform/tools/platform_backup_success_guard.py",
    }
    expected_run = 'set -euo pipefail\n/usr/bin/python3 -I "$BACKUP_GUARD_TOOL"'
    if (
        guard.get("shell") != "bash"
        or guard.get("env") != expected_env
        or not isinstance(guard.get("run"), str)
        or guard.get("run", "").strip() != expected_run
    ):
        issues.append("source-bound backup proof must run only the exact guard with exact Security source inputs")
    ensure_name = "Start or reuse the exact source-bound backup create"
    ensure_steps = [
        step for step in source_dispatch_steps
        if isinstance(step, dict) and step.get("name") == ensure_name
    ]
    expected_ensure_env = {
        "GH_TOKEN": "${{ github.token }}",
        "GITHUB_REPOSITORY": "${{ github.repository }}",
        "GITHUB_API_URL": "${{ github.api_url }}",
        "SOURCE_SECURITY_RUN_ID": "${{ github.event.workflow_run.id }}",
        "SOURCE_SECURITY_RUN_ATTEMPT": "${{ github.event.workflow_run.run_attempt }}",
        "TARGET_SHA": "${{ github.event.workflow_run.head_sha }}",
        "BACKUP_GUARD_TOOL": "${{ github.workspace }}/platform/tools/platform_backup_success_guard.py",
    }
    expected_ensure_if = (
        "steps.gate.outputs.deploy == 'true' && "
        "steps.gate.outputs.backup_required == 'true'"
    )
    expected_ensure_run = 'set -euo pipefail\n/usr/bin/python3 -I -B "$BACKUP_GUARD_TOOL" ensure-create'
    if len(ensure_steps) != 1:
        issues.append("source dispatch must contain exactly one gated backup create-or-reuse step")
    else:
        ensure = ensure_steps[0]
        if (
            set(ensure) != {"name", "id", "if", "shell", "env", "run"}
            or ensure.get("id") != "ensure-backup-create"
            or ensure.get("if") != expected_ensure_if
            or ensure.get("shell") != "bash"
            or ensure.get("env") != expected_ensure_env
            or not isinstance(ensure.get("run"), str)
            or ensure.get("run", "").strip() != expected_ensure_run
        ):
            issues.append(
                "source dispatch backup create-or-reuse must use exact route gate, closed source env and single canonical command"
            )
        gate_positions = [
            index for index, step in enumerate(source_dispatch_steps)
            if isinstance(step, dict) and step.get("id") == "gate"
        ]
        ensure_positions = [
            index for index, step in enumerate(source_dispatch_steps)
            if isinstance(step, dict) and step.get("name") == ensure_name
        ]
        if (
            len(gate_positions) != 1
            or len(ensure_positions) != 1
            or gate_positions[0] >= ensure_positions[0]
        ):
            issues.append("source dispatch backup create-or-reuse must follow the unique route gate")
    if set(recheck) != {"name", "if", "shell", "env", "run"}:
        issues.append("final backup recheck must not add bypass or error-masking keys")
    if (
        recheck.get("if") != "${{ needs.dispatch.outputs.backup_required != 'false' }}"
        or
        recheck.get("shell") != "bash"
        or recheck.get("env") != expected_env
        or not isinstance(recheck.get("run"), str)
        or recheck.get("run", "").strip() != expected_run
    ):
        issues.append("final backup recheck must conditionally use exact Security source inputs")
    dispatch_env = dispatch.get("env", {})
    dispatch_run = dispatch.get("run", "")
    expected_dispatch_env = {
        "GH_TOKEN": "${{ github.token }}",
        "DISPATCH_MODE": "${{ needs.dispatch.outputs.mode }}",
        "ROUTE_CLASS": "${{ needs.dispatch.outputs.route_class }}",
        "ROUTE_DEPLOYABLE": "${{ needs.dispatch.outputs.route_deployable }}",
        "ROUTE_RECOVERY_BOOTSTRAP_ONLY": "${{ needs.dispatch.outputs.route_recovery_bootstrap_only }}",
        "ROUTE_CANDIDATE_PACKAGING_ONLY": "${{ needs.dispatch.outputs.route_candidate_packaging_only }}",
        "ROUTE_DOCS_ONLY": "${{ needs.dispatch.outputs.route_docs_only }}",
        "ROUTE_STORAGE_OPERATIONS_ONLY": "${{ needs.dispatch.outputs.route_storage_operations_only }}",
        "ROUTE_OUT_OF_SCOPE_ONLY": "${{ needs.dispatch.outputs.route_out_of_scope_only }}",
        "ROUTE_FALLBACK": "${{ needs.dispatch.outputs.route_fallback }}",
        "BACKUP_REQUIRED": "${{ needs.dispatch.outputs.backup_required }}",
        "NO_BACKUP_NOOP_ONLY": "${{ needs.dispatch.outputs.no_backup_noop_only }}",
        "AUTODEPLOY_RUN_ID": "${{ github.run_id }}",
        "AUTODEPLOY_RUN_ATTEMPT": "${{ github.run_attempt }}",
        "HOST_TOOLS_SHA": "${{ needs.dispatch.outputs.host_tools_sha }}",
    }
    if (
        not isinstance(dispatch_env, dict)
        or dispatch_env != expected_dispatch_env
        or not isinstance(dispatch_run, str)
        or '"$BACKUP_REQUIRED" == "true"' not in dispatch_run
        or '"$BACKUP_REQUIRED" == "false"' not in dispatch_run
        or '[[ "$BACKUP_REQUIRED" == "true" || "$BACKUP_REQUIRED" == "false" ]]' not in dispatch_run
        or '"$NO_BACKUP_NOOP_ONLY" == "true"' not in dispatch_run
        or '"$NO_BACKUP_NOOP_ONLY" == "false"' not in dispatch_run
        or "baseline-reconcile)" not in dispatch_run
        or "No-backup baseline reconciliation requires an exact closed no-op-only route." not in dispatch_run
        or "No-op-only mode cannot be combined with a required backup." not in dispatch_run
        or '"$ROUTE_RECOVERY_BOOTSTRAP_ONLY" == "true"' not in dispatch_run
        or '"$ROUTE_DOCS_ONLY" == "true"' not in dispatch_run
        or '"$ROUTE_FALLBACK" == "false"' not in dispatch_run
        or '"$ROUTE_STORAGE_OPERATIONS_ONLY" == "false"' not in dispatch_run
        or '"$ROUTE_OUT_OF_SCOPE_ONLY" == "false"' not in dispatch_run
        or '"no_backup_noop_only": sys.argv[6]' not in dispatch_run
        or "backup requirement is missing or malformed" not in dispatch_run
    ):
        issues.append("child dispatch must fail closed on backup requirement and allow only closed no-op-only baseline routes")
    final_steps = final_job_config.get("steps")
    if not isinstance(final_steps, list):
        issues.append("final production dispatch job must define its ordered steps")
        final_steps = []
    names = [step.get("name") for step in final_steps if isinstance(step, dict)]
    try:
        if names.index("Revalidate current dev and exact successful Security run") >= names.index(dispatch_name):
            issues.append("current dev and Security source must be revalidated before child dispatch")
        if names.index(recheck_name) >= names.index(dispatch_name):
            issues.append("final backup recheck must precede the production child dispatch")
    except ValueError:
        issues.append("source revalidation, final backup recheck, and child dispatch must all be present")
    if set(dispatch) != {"name", "id", "shell", "env", "run"} or dispatch.get("id") != "dispatch-child":
        issues.append("production dispatch step must use only the exact child-output id and closed step keys")
    dispatch_run = dispatch.get("run")
    if not isinstance(dispatch_run, str):
        issues.append("production dispatch step must have a synchronous shell body")
        dispatch_run = ""
    endpoint = "/actions/workflows/platform-production-deploy.yml/dispatches"
    total_posts = sum(run.count("--request POST") for run in all_run_text)
    total_endpoints = sum(run.count(endpoint) for run in all_run_text)
    post_index = dispatch_run.find("--request POST")
    final_source_recheck = next(
        (
            step for step in final_steps
            if isinstance(step, dict)
            and step.get("name") == "Revalidate current dev and exact successful Security run"
        ),
        {},
    )
    freshness_body = final_source_recheck.get("run", "")
    if total_endpoints != 1 or total_posts != 1 or endpoint not in dispatch_run:
        issues.append("auto-deploy must have one post-proof production dispatch POST")
    guard_index = dispatch_run.find('"$DEPLOYMENT_GUARD_TOOL"')
    returned_id_index = dispatch_run.find('--return-dispatch-id "$dispatch_response"')
    reported_id_index = dispatch_run.find(
        'echo "dispatched_child_run_id=$dispatch_child_id" >> "$GITHUB_OUTPUT"'
    )
    response_index = dispatch_run.find('--confirm-dispatch-response "$dispatch_response"')
    status_check_index = dispatch_run.find('[[ "$dispatch_http_status" == "200" ]]')
    success_output_index = dispatch_run.find('echo "dispatched=true" >> "$GITHUB_OUTPUT"')
    suppression_index = dispatch_run.find('echo "dispatched=false" >> "$GITHUB_OUTPUT"')
    disposition_case_index = dispatch_run.find('case "$deployment_disposition" in')
    if (
        dispatch.get("shell") != "bash"
        or "set -euo pipefail" not in dispatch_run
        or 'platform_autodeploy_freshness_guard.py' not in freshness_body
        or '--response "$metadata_dir/dev.json"' not in freshness_body
        or '--expected-sha "$TARGET_SHA"' not in freshness_body
        or post_index < 0
        or guard_index < 0
        or returned_id_index < 0
        or reported_id_index < 0
        or status_check_index < 0
        or success_output_index < 0
        or suppression_index < 0
        or disposition_case_index < 0
        or not guard_index < disposition_case_index < suppression_index < post_index < status_check_index < returned_id_index < reported_id_index < response_index < success_output_index
        or "active|success)" not in dispatch_run
        or '[[ "$dispatch_child_id" =~ ^[1-9][0-9]{0,31}$ ]]' not in dispatch_run
        or "return_run_details" not in dispatch_run
        or dispatch_run.count('echo "dispatched=true" >> "$GITHUB_OUTPUT"') != 1
        or dispatch_run.count('echo "dispatched=false" >> "$GITHUB_OUTPUT"') != 1
        or "--retry" in dispatch_run
    ):
        issues.append("production dispatch must guard before POST and validate the returned child ID before success")
    summary_step = next(
        (
            step
            for step in final_steps
            if isinstance(step, dict) and step.get("name") == "Auto-deploy dispatch summary"
        ),
        {},
    )
    summary_env = summary_step.get("env")
    summary_run = summary_step.get("run")
    failure_result_index = (
        summary_run.find(
            "final source, backup, host readiness or dispatch confirmation failed; no success is implied."
        )
        if isinstance(summary_run, str)
        else -1
    )
    no_child_claim_index = (
        summary_run.rfind("no child was dispatched") if isinstance(summary_run, str) else -1
    )
    if (
        not isinstance(summary_env, dict)
        or summary_env.get("CHILD_DISPATCHED") != "${{ steps.dispatch-child.outputs.dispatched }}"
        or summary_env.get("CHILD_RUN_ID") != "${{ steps.dispatch-child.outputs.dispatched_child_run_id }}"
        or not isinstance(summary_run, str)
        or "Returned production child run ID:" not in summary_run
        or "Reconcile this exact run before any retry." not in summary_run
        or "Reconcile the exact-SHA workflow-run list before any retry." not in summary_run
        or "no success is implied" not in summary_run
        or failure_result_index < 0
        or no_child_claim_index < 0
        or no_child_claim_index > failure_result_index
    ):
        issues.append("auto-deploy summary must report only the returned child ID or an uncertain outcome")
    return issues


def extract_gate_invocations(text: str) -> list[str]:
    """Extract direct verifier and exact contour-selector gate IDs."""

    gates: list[str] = []
    for line in text.splitlines():
        parse_line = re.sub(r"\\[ \t]*$", "", line).strip()
        try:
            tokens = shlex.split(parse_line)
        except ValueError:
            tokens = []
        for index, token in enumerate(tokens):
            if token.endswith("platform_verify.py") and index + 1 < len(tokens):
                candidate = tokens[index + 1].strip("'\"")
                if not candidate.startswith("-"):
                    gates.append(candidate)
            if (
                token.endswith("platform_early_change_checks.py")
                and index + 2 < len(tokens)
                and tokens[index + 1] == "--contour"
            ):
                candidate = tokens[index + 2].strip("'\"")
                if candidate in {"backend-tool-contract", VERIFICATION_CONTOUR}:
                    gates.append(candidate)
        if not tokens:
            match = re.search(r"platform_verify\.py\s+([^\s'\"]+)", line)
            if match:
                gates.append(match.group(1))
    return gates


def _workflow_job_block(text: str, job_id: str) -> str:
    match = re.search(
        rf"^  {re.escape(job_id)}:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    return "" if match is None else match.group("body")


def security_status_permission_issues(security_text: str) -> list[str]:
    """Keep the CI status token on the two jobs that publish its result."""

    issues: list[str] = []
    job_blocks = {
        match.group("job_id"): match.group("body")
        for match in re.finditer(
            r"^  (?P<job_id>[A-Za-z0-9_-]+):\n"
            r"(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            security_text,
            re.MULTILINE | re.DOTALL,
        )
    }
    expected_publishers = {"status-start", "status-final"}
    for job_id in expected_publishers:
        block = job_blocks.get(job_id, "")
        if not block:
            issues.append(f"platform-security.yml is missing status publisher job {job_id}")
            continue
        if not re.search(
            r"^    permissions:\n(?:(?:^      [^\n]+\n?))*?"
            r"^      statuses:\s*write\s*$",
            block,
            re.MULTILINE,
        ):
            issues.append(f"platform-security.yml {job_id} must have statuses: write")
        if "/statuses/" not in block:
            issues.append(f"platform-security.yml {job_id} must publish a commit status")
    for job_id, block in job_blocks.items():
        if re.search(
            r"^    permissions:\n(?:(?:^      [^\n]+\n?))*?"
            r"^      statuses:\s*write\s*$",
            block,
            re.MULTILINE,
        ) and job_id not in expected_publishers:
            issues.append(
                f"platform-security.yml job {job_id} must not receive statuses: write"
            )
    return issues


def _workflow_step_blocks(job_block: str) -> tuple[str, ...]:
    """Return top-level GitHub Actions step blocks for one job."""

    lines = job_block.splitlines(keepends=True)
    starts = [
        index
        for index, line in enumerate(lines)
        if re.match(r"^      - ", line)
    ]
    return tuple(
        "".join(lines[start:end])
        for start, end in zip(starts, (*starts[1:], len(lines)))
    )


def early_change_order_workflow_issues(security_text: str) -> list[str]:
    """Require exact classifier-bound selectors in both existing owner jobs."""

    issues: list[str] = []
    expected_environment = {
        "PLATFORM_EARLY_ROUTE_DIGEST": "${{ needs.classifier.outputs.digest }}",
        "PLATFORM_EARLY_ROUTE_TARGET_SHA": "${{ needs.classifier.outputs.target_sha }}",
        "PLATFORM_EARLY_ROUTE_EVENT": "${{ needs.classifier.outputs.event }}",
        "PLATFORM_EARLY_ROUTE_CLASS": "${{ needs.classifier.outputs.class }}",
        "PLATFORM_EARLY_ROUTE_FALLBACK": "${{ needs.classifier.outputs.fallback }}",
        "PLATFORM_EARLY_ROUTE_GATES": "${{ needs.classifier.outputs.expected_gates }}",
        "PLATFORM_EARLY_ROUTE_ARTIFACT_ID": "${{ needs.classifier.outputs.route_artifact_id }}",
    }
    route_path = (
        "${{ runner.temp }}/platform-ci-route-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    job_contracts = (
        (
            "backend-static",
            "backend-tool-contract",
            "Run the complete tool-contract contour with verified owners first",
            "Download exact classifier artifact for owner ordering",
            "ci-backend/backend-tool-contract/manifest.json",
            "ci-backend/backend-tool-contract/summary.json",
        ),
        (
            "verification-contract",
            VERIFICATION_CONTOUR,
            "Run canonical verification contract and external catalog contour once",
            "Download exact classifier artifact for verification owner ordering",
            "ci-backend/verification-contract/manifest.json",
            "ci-backend/verification-contract/summary.json",
        ),
    )
    for job_id, contour, owner_name, download_name, manifest_path, summary_path in job_contracts:
        job = _workflow_job_block(security_text, job_id)
        if not job:
            issues.append(f"{job_id} is missing the exact owner-ordering job")
            continue
        if "classifier" not in _workflow_job_needs(job):
            issues.append(f"{job_id} owner ordering must depend on classifier")
        download_steps = tuple(
            step for step in _workflow_step_blocks(job) if download_name in step
        )
        if len(download_steps) != 1:
            issues.append(f"{job_id} must download one exact classifier artifact")
        else:
            download = download_steps[0]
            for marker in (
                "actions/download-artifact@018cc2cf5baa6db3ef3c5f8a56943fffe632ef53",
                "artifact-ids: ${{ needs.classifier.outputs.route_artifact_id }}",
                f"path: {route_path}",
            ):
                if marker not in download:
                    issues.append(f"{job_id} classifier artifact download is not source-bound")
                    break
        owner_steps = tuple(
            step for step in _workflow_step_blocks(job) if owner_name in step
        )
        if len(owner_steps) != 1:
            issues.append(f"{job_id} must invoke the complete {contour} contour once")
            continue
        owner_step = owner_steps[0]
        command = re.sub(r"\\[ \t]*\n[ \t]*", " ", owner_step)
        invocation = re.compile(
            rf"\.venv_platform/bin/python\s+tools/platform_early_change_checks\.py\s+"
            rf"--contour\s+{re.escape(contour)}(?:\s|$)"
        )
        if command.count("tools/platform_early_change_checks.py") != 1 or not invocation.search(
            command
        ):
            issues.append(f"{job_id} must call its exact early owner selector once")
        expected_arguments = (
            '--manifest "$RUNNER_TEMP/platform-ci-route-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT/classifier-manifest.json"',
            '--event-payload "$GITHUB_EVENT_PATH"',
            '--repo-root "$GITHUB_WORKSPACE"',
            '--expected-digest "$PLATFORM_EARLY_ROUTE_DIGEST"',
            '--expected-target-sha "$PLATFORM_EARLY_ROUTE_TARGET_SHA"',
            '--expected-event "$PLATFORM_EARLY_ROUTE_EVENT"',
            '--expected-class "$PLATFORM_EARLY_ROUTE_CLASS"',
            '--expected-fallback "$PLATFORM_EARLY_ROUTE_FALLBACK"',
            '--expected-gates "$PLATFORM_EARLY_ROUTE_GATES"',
            '--expected-run-id "$GITHUB_RUN_ID"',
            '--expected-run-attempt "$GITHUB_RUN_ATTEMPT"',
            '--expected-artifact-id "$PLATFORM_EARLY_ROUTE_ARTIFACT_ID"',
            f"--manifest-output {manifest_path}",
            f"--summary-output {summary_path}",
        )
        if any(marker not in command for marker in expected_arguments):
            issues.append(f"{job_id} selector is missing an exact route input or output")
        for key, value in expected_environment.items():
            if not re.search(
                rf"^\s{{10}}{re.escape(key)}:\s*{re.escape(value)}\s*$",
                owner_step,
                re.MULTILINE,
            ):
                issues.append(f"{job_id} selector does not bind every classifier output")
                break
        if "--focused" in owner_step or "continue-on-error" in owner_step:
            issues.append(f"{job_id} selector must retain the full fail-closed contour")

    verification = _workflow_job_block(security_text, "verification-contract")
    condition = re.search(r"^    if:\s*(?P<value>[^\n]+)", verification, re.MULTILINE)
    if (
        condition is None
        or "always()" not in condition.group("value")
        or "needs.classifier.result == 'success'" not in condition.group("value")
        or "needs.host-tools-pin-preflight.result == 'success'" not in condition.group("value")
        or "inputs.proof_mode != 'baseline-runtime'" not in condition.group("value")
        or "permissions:\n      contents: read" not in verification
    ):
        issues.append("verification-contract must preserve its required read-only job conditions")
    return issues


def host_tools_candidate_artifact_zip_curl_blocks(workflow_text: str) -> tuple[str, ...]:
    """Find every artifact ZIP download curl command in the candidate workflow.

    The workflow uses one shell command per download, with backslash-continued
    options. Joining only those continuations keeps this contract independent
    of surrounding YAML step names and catches a newly added artifact download
    automatically.
    """

    lines = workflow_text.splitlines(keepends=True)
    commands: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not re.match(r"^\s*curl(?:\s|$)", line):
            index += 1
            continue
        command = line
        while line.rstrip().endswith("\\") and index + 1 < len(lines):
            index += 1
            line = lines[index]
            command += line
        if re.search(r"/actions/artifacts/[^\s\"']+/zip(?:[^A-Za-z0-9_]|$)", command):
            commands.append(command)
        index += 1
    return tuple(commands)


def _checkout_credential_issues(workflow_name: str, workflow_text: str) -> list[str]:
    """Ensure every checkout step disables the persistent git credential."""

    issues: list[str] = []
    checkout_steps = [
        step
        for job_match in re.finditer(
            r"^  [A-Za-z0-9_-]+:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            workflow_text,
            re.MULTILINE | re.DOTALL,
        )
        for step in _workflow_step_blocks(job_match.group("body"))
        if re.search(
            r"^\s*(?:-\s*)?uses:\s*actions/checkout@",
            step,
            re.MULTILINE,
        )
    ]
    if not checkout_steps:
        issues.append(f"{workflow_name} must enumerate at least one checkout step")
        return issues
    for index, step in enumerate(checkout_steps, start=1):
        if not re.search(
            r"^\s+persist-credentials:\s*false\s*$",
            step,
            re.MULTILINE,
        ):
            issues.append(
                f"{workflow_name} checkout step {index} must set persist-credentials: false"
            )
    return issues


def _workflow_job_needs(job_block: str) -> set[str]:
    """Return the dependency IDs declared by a job's needs field."""

    match = re.search(
        r"^    needs:[ \t]*(?P<inline>[^\n]*)\n?(?P<items>(?:^      -[ \t]*[^\n]+\n?)*)",
        job_block,
        re.MULTILINE,
    )
    if match is None:
        return set()
    dependencies: set[str] = set()
    inline = match.group("inline").strip()
    if inline:
        if inline.startswith("[") and inline.endswith("]"):
            dependencies.update(
                item.strip().strip("'\"")
                for item in inline[1:-1].split(",")
                if item.strip()
            )
        else:
            dependencies.add(inline.strip("'\""))
    dependencies.update(
        item.strip()[2:].strip("'\"")
        for item in match.group("items").splitlines()
        if item.strip().startswith("-")
    )
    return dependencies


def _production_job_secret_names(job_block: str) -> set[str]:
    """Return explicit production secret references in one job body."""

    return set(re.findall(r"secrets\.([A-Za-z0-9_]+)", job_block))


def _production_secret_scope_issues(production_text: str) -> list[str]:
    """Verify the immutable-candidate to secret-bearing production DAG.

    The classifier artifact is validated in a separate, secret-free job before
    the release build. The release artifact is constructed in a separate,
    non-environment job. The production job is an artifact consumer only: it
    receives the production environment and SSH secrets, but never checks out
    or executes repository/candidate source. Keep
    these checks textual and dependency-free so the contract can run before
    any CI environment is provisioned.
    """

    issues: list[str] = []
    jobs = {
        job_id: _workflow_job_block(production_text, job_id)
        for job_id in (
            "validate-dispatch",
            "validate-classifier",
            "build-host-tools",
            "host-capability-preflight",
            "build-release",
            "build-deploy-release",
            "validate-security-provenance",
            "preflight",
            "production",
            "publish-noop-source-receipt",
        )
    }
    for job_id, job in jobs.items():
        if not job:
            issues.append(f"production deploy workflow is missing its {job_id} job")
    if not jobs["production"]:
        return issues

    validator = jobs["validate-dispatch"]
    classifier = jobs["validate-classifier"]
    build = jobs["build-release"]
    deploy_build = jobs["build-deploy-release"]
    security_provenance = jobs["validate-security-provenance"]
    production = jobs["production"]

    # Dispatch validation must execute even when a caller supplies malformed
    # inputs. Every mode branch must depend on its successful result.
    if validator:
        if "if: ${{ always() }}" not in validator:
            issues.append("deployment dispatch validation must always run")
        if "platform_workflow_input_guard.py deployment" not in validator:
            issues.append("deployment dispatch validation must create the canonical handoff")
        if 'case "$DEPLOY_MODE" in' not in validator:
            issues.append("deployment dispatch validation must validate mode before branches")
    for branch in (
        "validate-classifier",
        "build-host-tools",
        "host-capability-preflight",
        "build-release",
        "preflight",
        "production",
    ):
        branch_job = jobs[branch]
        if branch_job and "needs: validate-dispatch" not in branch_job and "- validate-dispatch" not in branch_job:
            issues.append(f"production deploy {branch} job must depend on dispatch validation")
        if branch_job and "needs.validate-dispatch.result == 'success'" not in branch_job:
            issues.append(f"production deploy {branch} job must propagate dispatch-validation failure")

    if classifier:
        if "actions/checkout@" not in classifier:
            issues.append("classifier prerequisite must checkout the trusted validator")
        if "platform_production_classifier_artifact.py" not in classifier:
            issues.append("classifier prerequisite must invoke the canonical parser")
        if "ref: ${{ steps.trusted_classifier_default.outputs.sha }}" not in classifier:
            issues.append("classifier prerequisite must pin validator checkout to trusted dev SHA")
        if "ref: ${{ env.TARGET_SHA }}" in classifier:
            issues.append("classifier prerequisite must not checkout candidate source")
        if "environment: production" in classifier or _production_job_secret_names(classifier):
            issues.append("classifier prerequisite must be secret-free")
        if "--max-filesize 4194304" not in classifier:
            issues.append("classifier prerequisite API reads must be bounded")
        if "if: ${{ always() }}" not in classifier or "Remove trusted classifier validator" not in classifier:
            issues.append("classifier prerequisite must cleanup its trusted checkout")
    elif build or deploy_build:
        issues.append("classifier prerequisite job is required before candidate build")

    host_build = jobs["build-host-tools"]
    host_preflight = jobs["host-capability-preflight"]
    preflight = jobs["preflight"]
    if host_build:
        host_build_step = next(
            (
                step
                for step in _workflow_step_blocks(host_build)
                if "- name: Build and verify deterministic host-tools bundle" in step
            ),
            "",
        )
        if "environment: production" in host_build or _production_job_secret_names(host_build):
            issues.append("host-tools bundle builder must be secret-free")
        if "actions/checkout@" not in host_build or "ref: ${{ env.TARGET_SHA }}" not in host_build:
            issues.append("host-tools bundle builder must checkout the exact target source as pin metadata")
        if "fetch-depth: 0" not in host_build or "path: target-source" not in host_build:
            issues.append("host-tools bundle builder must retain complete target history for pin validation")
        if "platform_host_tools_pin.py" not in host_build or "resolve_host_tools_pin" not in host_build:
            issues.append("host-tools bundle builder must resolve the repository-owned host-tools pin")
        if "path: host-tools-source" not in host_build or "ref: ${{ steps.resolve_host_tools_pin.outputs.host_tools_sha }}" not in host_build:
            issues.append("host-tools bundle builder must checkout the exact pinned host-tools source")
        if "platform_host_tools_bundle.py" not in host_build or '"$host_tools_source/platform/tools/platform_host_tools_bundle.py"' not in host_build:
            issues.append("host-tools bundle builder must invoke the canonical deterministic builder")
        if '--source-sha "$HOST_TOOLS_SHA"' not in host_build_step or '--expected-source-sha "$HOST_TOOLS_SHA"' not in host_build_step:
            issues.append("host-tools bundle manifest must bind to HOST_TOOLS_SHA")
        if '--source-sha "$TARGET_SHA"' in host_build_step or '--expected-source-sha "$TARGET_SHA"' in host_build_step:
            issues.append("host-tools bundle must not bind its generation to TARGET_SHA")
        if "actions/upload-artifact@" not in host_build or "artifact_digest:" not in host_build:
            issues.append("host-tools bundle builder must publish the exact API-digested bundle")
        if "id-token: write" in host_build or "attestations: write" in host_build:
            issues.append("host-tools bundle builder must not depend on online signing permissions")
        if "artifact_id:" not in host_build or "artifact_digest:" not in host_build:
            issues.append("host-tools bundle builder must expose exact artifact outputs")
        if "id: publish-host-tools" not in host_build:
            issues.append("host-tools bundle upload must have a stable output step")
        if (
            "host_tools_toolset_version: ${{ steps.build-host-tools-bundle.outputs.host_tools_toolset_version }}"
            not in host_build
            or "printf 'host_tools_toolset_version=%s\\n' \"$host_tools_toolset_version\" >> \"$GITHUB_OUTPUT\""
            not in host_build_step
        ):
            issues.append("host-tools bundle builder must export the trusted pinned toolset version")
        if "if: ${{ always() }}" not in host_build or "Remove host-tools build data" not in host_build:
            issues.append("host-tools bundle builder must always clean its temporary data")
        if "inputs.mode == 'deploy' || inputs.mode == 'preflight'" not in host_build:
            issues.append("host-tools bundle builder must cover both production dispatch modes")
    if host_preflight:
        if "environment: production" not in host_preflight:
            issues.append("host capability preflight must own the production environment")
        if "needs.validate-dispatch.result == 'success'" not in host_preflight:
            issues.append("host capability preflight must depend on exact dispatch provenance validation")
        if "TARGET_SHA: ${{ github.sha }}" not in host_preflight:
            issues.append("host capability preflight source checkout must bind to the validated workflow SHA")
        if "- build-host-tools" not in host_preflight:
            issues.append("host capability preflight must wait for the exact host-tools artifact")
        if "needs.build-host-tools.result == 'success'" not in host_preflight:
            issues.append("host capability preflight must propagate bundle-builder failure")
        if "actions/download-artifact@" not in host_preflight or "artifact-ids:" not in host_preflight:
            issues.append("host capability preflight must download the exact bundle artifact")
        if "HOST_TOOLS_SHA: ${{ needs.build-host-tools.outputs.host_tools_sha }}" not in host_preflight:
            issues.append("host capability preflight must consume the pinned HOST_TOOLS_SHA output")
        if "/opt/oldsparky/platform/shared/host-tools/${{ needs.build-host-tools.outputs.host_tools_sha }}" not in host_preflight:
            issues.append("host capability preflight must address the pinned host-tools generation")
        if (
            "Checkout exact source containing shared host verifier" not in host_preflight
            or "ref: ${{ env.TARGET_SHA }}" not in host_preflight
            or "path: target-source" not in host_preflight
            or "fetch-depth: 1" not in host_preflight
            or "persist-credentials: false" not in host_preflight
        ):
            issues.append("host capability preflight must checkout the exact target only for the shared verifier")
        verifier_source_at = host_preflight.find('"$GITHUB_WORKSPACE/host-tools-source/platform/tools/platform_host_tools_bundle.py" verify')
        verifier_extract_at = host_preflight.find('/usr/bin/unzip -qq -n "$bundle_path"')
        if not (0 <= verifier_source_at < verifier_extract_at):
            issues.append("host capability preflight must verify bundle data from the exact clean C checkout before extraction")
        for command in ("/usr/bin/zipinfo", "/usr/bin/unzip", "files.sha256", "files.modes"):
            if command not in host_preflight:
                issues.append(f"host capability preflight must validate bundle data with {command}")
        shared_verifier_source = (
            PLATFORM_ROOT / "tools" / "platform_host_tools_installed_check.py"
        ).read_text(encoding="utf-8")
        fixed_remote_check_patterns = (
            r'_remote\(remote,\s*"/usr/bin/id",\s*"-u",\s*stage="host_identity"\)',
            r'_remote\(remote,\s*"/usr/bin/test",\s*"-d",\s*generation,\s*stage="generation_presence"\)',
            r'_remote\(\s*remote,\s*"/usr/bin/test",\s*"!",\s*"-L",\s*generation,\s*stage="generation_symlink",?\s*\)',
            r'_remote\(\s*remote,\s*"/usr/bin/stat",\s*"-c",\s*"%F:%u:%g:%h:%a",\s*"--",\s*generation,\s*stage="generation_metadata",?\s*\)',
            r'_remote\(\s*remote,\s*"/usr/bin/stat",\s*"-c",\s*"%F:%u:%g:%h:%a:%n",\s*"--",\s*\*paths,\s*stage="member_metadata",\s*timeout=60,\s*max_output=MAX_REMOTE_OUTPUT,\s*\)',
            r'_remote\(\s*remote,\s*"/usr/bin/sha256sum",\s*"--",\s*\*paths,\s*stage="member_digest",\s*timeout=60,\s*max_output=MAX_REMOTE_OUTPUT,\s*\)',
        )
        for pattern in fixed_remote_check_patterns:
            if re.search(pattern, shared_verifier_source, flags=re.DOTALL) is None:
                issues.append(
                    "shared host verifier must bind each fixed remote command to its closed diagnostic stage: "
                    + pattern
                )
        exact_batch_contract_markers = (
            "digests, modes, strict=True",
            '(f"{generation}/manifest.json", manifest_hash, "444")',
            '(f"{generation}/capabilities.txt", capabilities_hash, "444")',
            "paths = [path for path, _digest, _mode in rows]",
            'f"regular file:0:0:1:{mode}:{path}\\n"',
            'f"{digest}  {path}\\n"',
            "if metadata != expected_metadata:",
            "if actual_digests != expected_digests:",
        )
        if any(marker not in shared_verifier_source for marker in exact_batch_contract_markers):
            issues.append(
                "shared host verifier must compare exact ordered metadata and digest batches, including root-file rechecks"
            )
        if any(marker in host_preflight for marker in ("bash -s", "python -c", "platform_host_tools_install.py")):
            issues.append("host capability preflight must not execute dynamic or self-installing code")
        shared_verifier_markers = (
            '"$GITHUB_WORKSPACE/target-source/platform/tools/platform_host_tools_installed_check.py"',
            '--source-sha "$HOST_TOOLS_SHA"',
            '--toolset-version "$HOST_TOOLS_TOOLSET_VERSION"',
            '--contract-dir "$RUNNER_TEMP/host-tools-download/contract"',
        )
        if any(marker not in host_preflight for marker in shared_verifier_markers):
            issues.append("host capability preflight must invoke the shared verifier with the staged exact-pin contract")
        capability_contract_markers = (
            'source_sha != sys.argv[8] or version != sys.argv[9]',
            'if version == "production-host-tools-v3":',
            'elif version == "production-host-tools-v4":',
            'capabilities_path.read_text(encoding="ascii") != expected_capabilities',
        )
        if any(marker not in host_preflight for marker in capability_contract_markers):
            issues.append(
                "host-tools artifact validation must bind the exact v3/v4 capability layout to the trusted pin"
            )
        legacy_capability_tuple = (
            "artifact_prepare",
            "input_guard",
            "production_dispatcher",
            "production_supervisor",
            "production_deploy_control",
            "release_baseline",
            "retained_load_export_cleanup",
            "retained_load_source_binding",
            "python_isolated",
            "python_bytecode_disabled",
        )
        capability_assignment = re.search(
            r"(?ms)^ {10}capabilities = \(\n(?P<body>.*?)^ {10}\)",
            host_preflight,
        )
        try:
            declared_legacy_capabilities = (
                ast.literal_eval("(" + capability_assignment.group("body") + ")")
                if capability_assignment is not None
                else None
            )
        except (SyntaxError, ValueError):
            declared_legacy_capabilities = None
        if declared_legacy_capabilities != legacy_capability_tuple:
            issues.append("host-tools artifact validation must declare the exact legacy v3 capability tuple")
        cpu_capability_append = 'capabilities += ("cpu_diagnostic_plan_control",)'
        v4_branch_start = host_preflight.find('elif version == "production-host-tools-v4":')
        v4_branch_end = host_preflight.find("\n          else:", v4_branch_start)
        cpu_capability_position = host_preflight.find(cpu_capability_append)
        if (
            v4_branch_start < 0
            or v4_branch_end < 0
            or cpu_capability_position < v4_branch_start
            or cpu_capability_position >= v4_branch_end
            or host_preflight.count(cpu_capability_append) != 1
        ):
            issues.append("host-tools CPU diagnostic capability must be added only in the exact v4 branch")
        trusted_version_plumbing = (
            "host_tools_toolset_version: ${{ needs.build-host-tools.outputs.host_tools_toolset_version }}",
            "HOST_TOOLS_TOOLSET_VERSION: ${{ needs.build-host-tools.outputs.host_tools_toolset_version }}",
        )
        if any(marker not in host_preflight for marker in trusted_version_plumbing):
            issues.append("host capability preflight must consume the trusted pinned toolset version")
        for job_name, job_block in (("preflight", preflight), ("production", jobs["production"])):
            if (
                "HOST_TOOLS_TOOLSET_VERSION: ${{ needs.host-capability-preflight.outputs.host_tools_toolset_version }}"
                not in job_block
            ):
                issues.append(f"production deploy {job_name} must consume the trusted pinned toolset version")
        if "scp " in host_preflight or "platform-production-deploy-remote" in host_preflight:
            issues.append("host capability preflight must not upload a bundle or deploy artifact")
        if (
            "if: ${{ always() }}" not in host_preflight
            or "Remove host capability verifier material" not in host_preflight
        ):
            issues.append("host capability preflight must always clean its verifier material")
        if "inputs.mode == 'deploy' || inputs.mode == 'preflight'" not in host_preflight:
            issues.append("host capability preflight must cover both production dispatch modes")

        steps = _workflow_step_blocks(host_preflight)
        verifier_steps = [
            step for step in steps
            if "- name: Validate root SSH identity and installed generation" in step
        ]
        if len(verifier_steps) != 1:
            issues.append("host capability preflight must run exactly one shared generation verifier")
        elif not all(
            marker in verifier_steps[0]
            for marker in (
                "platform_host_tools_installed_check.py",
                "--source-sha \"$HOST_TOOLS_SHA\"",
                "--toolset-version \"$HOST_TOOLS_TOOLSET_VERSION\"",
                "--contract-dir \"$RUNNER_TEMP/host-tools-download/contract\"",
            )
        ):
            issues.append("host capability preflight shared verifier must use the staged exact-pin contract")
        if any("- name: Probe immutable host dispatcher capabilities" in step for step in steps):
            issues.append("host capability preflight must not retain a duplicate inline dispatcher verifier")
        if not re.search(r'HOST_KEY_FINGERPRINT = "SHA256:[A-Za-z0-9+/+=]+"', shared_verifier_source):
            issues.append("shared host verifier must pin the production SSH host key")
        ssh_setup_markers = (
            "ssh-keyscan -T 3 -t ed25519",
            "ssh-keygen -lf",
            "StrictHostKeyChecking yes",
            "platform-host-capability-ssh",
        )
        if any(marker not in host_preflight for marker in ssh_setup_markers):
            issues.append("host capability preflight must stage the pinned SSH identity safely")

    if preflight:
        preflight_needs = _workflow_job_needs(preflight)
        if "host-capability-preflight" not in preflight_needs:
            issues.append("production preflight must wait for the immutable host capability gate")
        if "needs.host-capability-preflight.result == 'success'" not in preflight:
            issues.append("production preflight must propagate host capability failure")
        if "python3.12 -I -B \"$HOST_TOOLS_DISPATCHER\"" not in preflight:
            issues.append("production preflight must invoke the immutable host-tools dispatcher")
        if "current/tools/platform_workflow_remote_dispatch.py" in preflight:
            issues.append("production preflight must not use the mutable dispatcher fallback")
        if "HOST_TOOLS_SHA: ${{ needs.host-capability-preflight.outputs.host_tools_sha }}" not in preflight:
            issues.append("production preflight must consume the pinned HOST_TOOLS_SHA output")
        if "/opt/oldsparky/platform/shared/host-tools/${{ github.sha }}" in preflight:
            issues.append("production preflight must not derive host-tools path from TARGET_SHA")

    # The normal deploy producer may start before host readiness. Baseline and
    # recovery producers retain their authenticated baseline/runtime gates.
    action_dir = REPO_ROOT / ".github/actions/platform-release-build"
    action_source = (action_dir / "action.yml").read_text(encoding="utf-8")
    builder_source = (action_dir / "build.sh").read_text(encoding="utf-8")
    handoff_source = (action_dir / "validate-handoff.sh").read_text(encoding="utf-8")
    for job_id, candidate in (("build-deploy-release", deploy_build), ("build-release", build)):
        if not candidate:
            continue
        if "environment: production" in candidate or _production_job_secret_names(candidate):
            issues.append(f"{job_id} must remain a secret-free candidate job")
        if "id-token: write" in candidate or "attestations: write" in candidate:
            issues.append(f"{job_id} must not require online artifact signing permissions")
        if "ref: ${{ github.workflow_sha }}" not in candidate:
            issues.append(f"{job_id} must load the builder from the immutable workflow source")
        if "uses: ./trusted-release-builder/.github/actions/platform-release-build" not in candidate:
            issues.append(f"{job_id} must use the shared trusted release builder action")
        if "artifact_id: ${{ steps.release-builder.outputs.artifact-id }}" not in candidate or "artifact_digest: ${{ steps.release-builder.outputs.artifact-digest }}" not in candidate:
            issues.append(f"{job_id} must expose exact artifact ID and digest outputs")
        if "needs.validate-classifier.result == 'success'" not in candidate:
            issues.append(f"{job_id} must require successful classifier validation")
        if "- validate-classifier" not in candidate:
            issues.append(f"{job_id} must depend on classifier validation")
    deploy_needs = _workflow_job_needs(deploy_build)
    if "validate-dispatch" not in deploy_needs or "validate-classifier" not in deploy_needs:
        issues.append("normal deploy builder must depend on dispatch and classifier validation")
    all_job_ids = re.findall(r"^  ([A-Za-z0-9_-]+):\s*$", production_text, re.MULTILINE)
    job_blocks = {job_id: _workflow_job_block(production_text, job_id) for job_id in all_job_ids}
    deploy_ancestors: set[str] = set()
    pending = list(deploy_needs)
    while pending:
        parent = pending.pop()
        if parent in deploy_ancestors:
            continue
        deploy_ancestors.add(parent)
        pending.extend(_workflow_job_needs(job_blocks.get(parent, "")) - deploy_ancestors)
    forbidden_deploy_ancestors = {
        "host-capability-preflight",
        "validate-active-baseline",
        "validate-baseline-runtime-proof",
        "validate-recovery-baseline",
    }
    if deploy_ancestors & forbidden_deploy_ancestors:
        issues.append("normal deploy builder must have no host-capability or baseline-proof ancestor")
    if "inputs.mode == 'deploy'" not in deploy_build:
        issues.append("parallel candidate builder must be limited to normal deploy mode")
    baseline_needs = _workflow_job_needs(build)
    if not {"validate-active-baseline", "validate-baseline-runtime-proof", "validate-recovery-baseline"}.issubset(baseline_needs):
        issues.append("baseline/recovery builder must retain baseline and runtime proof dependencies")
    for required in (
        "inputs.mode == 'baseline-reconcile'",
        "inputs.no_backup_noop_only != true",
        "needs.validate-active-baseline.outputs.cumulative_no_op == 'false'",
        "inputs.mode == 'recovery-deploy'",
        "needs.validate-recovery-baseline.outputs.runtime_required == 'true'",
    ):
        if required not in build:
            issues.append(f"baseline/recovery builder must preserve its no-op and proof gates: {required}")
    action_markers = (
        "using: composite",
        "actions/download-artifact@",
        "actions/checkout@",
        "ref: ${{ inputs.target-sha }}",
        "actions/setup-python@",
        'python-version: "3.12"',
        "actions/upload-artifact@",
        "if-no-files-found: error",
        "if: ${{ always() }}",
        "Remove candidate build tree",
        "platform-release-artifact-${{ github.run_id }}-${{ github.run_attempt }}",
    )
    if any(marker not in action_source for marker in action_markers):
        issues.append("shared release builder must validate, build, publish and clean the exact run artifact")
    if "actions/attest-build-provenance@" in action_source:
        issues.append("shared release builder must not require online artifact attestation")
    if 'git -C "$GITHUB_WORKSPACE/target-source" rev-parse HEAD' not in action_source:
        issues.append("shared builder must bind the separate candidate checkout to TARGET_SHA")
    if "platform_build_release.sh" not in builder_source or 'sudo env -i' not in builder_source:
        issues.append("shared builder must invoke the hardened release builder with an allowlisted environment")
    if (
        "HANDOFF_MODE: preflight" not in action_source
        or 'mode != "preflight" or payload.get("mode") != mode' not in handoff_source
        or 'payload.get("schema") not in (1, "1")' not in handoff_source
        or "if set(payload) != expected:" not in handoff_source
    ):
        issues.append("shared builder must accept only the closed schema-1 preflight bootstrap handoff")
    if '"$venv_base_python" != "$expected_python"' not in (PLATFORM_ROOT / "tools/platform_build_release.sh").read_text(encoding="utf-8"):
        issues.append("candidate release builder must bind its venv to the selected Python runtime")
    if 'payload.get("target_sha") != target_sha' not in handoff_source or 'payload.get("classifier_run_attempt") != attempt' not in handoff_source:
        issues.append("shared builder handoff must remain bound to exact target and classifier attempt")
    security_needs = _workflow_job_needs(security_provenance)
    if not {
        "build-release",
        "build-deploy-release",
        "validate-active-baseline",
    }.issubset(security_needs):
        issues.append("security provenance validator must wait for the mode-selected release producer")
    for selected in (
        "inputs.mode == 'deploy' && needs.build-deploy-release.result == 'success'",
        "inputs.mode == 'recovery-deploy' && needs.build-release.result == 'success'",
        "inputs.mode == 'baseline-reconcile' &&\n         needs.build-release.result == 'success' &&\n         needs.validate-active-baseline.result == 'success' &&\n         needs.validate-active-baseline.outputs.cumulative_no_op == 'false'",
    ):
        if selected not in security_provenance:
            issues.append("security provenance validator must require the producer selected by mode")

    noop_receipt = jobs["publish-noop-source-receipt"]
    if noop_receipt:
        noop_needs = _workflow_job_needs(noop_receipt)
        if {"build-release", "build-deploy-release"} & noop_needs:
            issues.append("no-op source receipt must avoid both release builders")
        if "- host-capability-preflight" not in noop_receipt:
            issues.append("no-op source receipt must depend on host capability preflight")
        if "needs.host-capability-preflight.result == 'success'" not in noop_receipt:
            issues.append("no-op source receipt must require successful host capability preflight")
        if "needs.host-capability-preflight.outputs.baseline_identity" not in noop_receipt:
            issues.append("no-op source receipt must consume the direct host capability baseline output")

    job_env = re.search(
        r"^    env:\n(?P<body>.*?)(?=^    steps:\n)",
        production,
        re.MULTILINE | re.DOTALL,
    )
    if job_env and re.search(r"PROD_SSH_(?:HOST|USER|KEY)|secrets\.", job_env.group("body")):
        issues.append("production job-level env must not expose production SSH secrets")

    if "environment: production" not in production:
        issues.append("production deploy job must own the production environment")
    if "ref: ${{ env.TARGET_SHA }}" in production:
        issues.append("production secret job must not checkout candidate source")
    if "ref: ${{ steps.trusted_classifier_default.outputs.sha }}" not in production:
        issues.append("production secret job must checkout only the trusted validator")
    if "current/tools/platform_workflow_remote_dispatch.py" in production:
        issues.append("production secret job must invoke only the immutable host-tools dispatcher")
    if "HOST_TOOLS_SHA: ${{ needs.host-capability-preflight.outputs.host_tools_sha }}" not in production:
        issues.append("production secret job must consume the pinned HOST_TOOLS_SHA output")
    if "/opt/oldsparky/platform/shared/host-tools/${{ github.sha }}" in production:
        issues.append("production secret job must not derive host-tools path from TARGET_SHA")
    if "python3.12 -I -B \"$HOST_TOOLS_DISPATCHER\"" not in production:
        issues.append("production secret job must invoke the immutable host-tools dispatcher with python isolated mode")
    if "platform_production_classifier_artifact.py" not in production:
        issues.append("production secret job must invoke the canonical classifier parser")
    candidate_markers = (
        "platform_build_release.sh",
        "platform_build_release.py",
        "platform_load.py",
        "platform_live_launch_report.py",
    )
    for marker in candidate_markers:
        if marker in production:
            issues.append(f"production secret job must not execute candidate code: {marker}")
    if "actions/download-artifact@" not in production:
        issues.append("production secret job must consume the immutable artifact via download-artifact")
    if "id-token: write" in production or "attestations: write" in production:
        issues.append("production secret job must not receive candidate-build signing permissions")

    # The production consumer must wait for both validation and a successful
    # candidate build. A skipped or failed build must never become a deploy.
    production_needs = _workflow_job_needs(production)
    for dependency in (
        "validate-dispatch",
        "validate-classifier",
        "host-capability-preflight",
        "build-release",
        "build-deploy-release",
    ):
        if dependency not in production_needs:
            issues.append(f"production deploy job must need {dependency}")
    for expression in (
        "needs.validate-dispatch.result == 'success'",
        "needs.validate-classifier.result == 'success'",
        "needs.host-capability-preflight.result == 'success'",
        "needs.build-deploy-release.result == 'success'",
        "needs.build-release.result == 'success'",
        "inputs.mode == 'deploy'",
    ):
        if expression not in production:
            issues.append(f"production deploy job must require {expression}")
    production_deploy_step = next(
        (
            step
            for step in _workflow_step_blocks(production)
            if re.search(
                r"^      - name:\s*Run production preflight or deployment\s*$",
                step,
                re.MULTILINE,
            )
        ),
        "",
    )
    if (
        (build and "continue-on-error" in build)
        or not production_deploy_step
        or "continue-on-error" in production_deploy_step
    ):
        issues.append("production candidate/build jobs must propagate failures")
    conditionally_optional_receipts = {
        "Create exact actual-deployment mode receipt",
        "Upload exact actual-deployment mode receipt",
    }
    optional_receipt_expression = (
        "continue-on-error: ${{ inputs.mode == 'recovery-deploy' || "
        "(inputs.mode == 'baseline-reconcile' "
        "&& steps.production_deploy.outputs.deployed_source_sha == '') }}"
    )
    optional_timing_diagnostics = {
        "Assemble source-bound release timing evidence",
        "Upload private release timing evidence",
    }
    production_steps = _workflow_step_blocks(production)
    for step in production_steps:
        name_match = re.search(r"^      - name:\s*(.*?)\s*$", step, re.MULTILINE)
        if name_match is None:
            continue
        name = name_match.group(1)
        if name in conditionally_optional_receipts:
            if optional_receipt_expression not in step:
                issues.append(
                    f"{name} must fail closed for deploy and app-bearing baseline reconciliation"
                )
        elif name in optional_timing_diagnostics:
            if "continue-on-error: true" not in step:
                issues.append(f"{name} must remain diagnostic and best-effort")
            if "if: ${{ always() }}" not in step:
                issues.append(f"{name} must run after every actual install mode")
        elif "continue-on-error" in step:
            issues.append(f"production step must propagate failure: {name}")

    ordered_receipt_steps = (
        "Create exact actual-deployment mode receipt",
        "Upload exact actual-deployment mode receipt",
        "Upload opened-release reconciliation evidence",
        "Remove private deployment receipts",
        "Mark production deployment successful",
    )
    receipt_positions = {
        name: next(
            (index for index, step in enumerate(production_steps) if re.search(
                rf"^      - name:\s*{re.escape(name)}\s*$", step, re.MULTILINE,
            )),
            None,
        )
        for name in ordered_receipt_steps
    }
    if any(position is None for position in receipt_positions.values()) or list(receipt_positions.values()) != sorted(
        position for position in receipt_positions.values() if position is not None
    ):
        issues.append("production success status must follow receipt uploads and private receipt cleanup")

    exact_artifact_name = "platform-release-artifact-${{ github.run_id }}-${{ github.run_attempt }}"
    if exact_artifact_name not in production:
        issues.append("production deploy must download the exact current-run release artifact")
    for marker in (
        "PUBLISHED_ARTIFACT_ID: ${{ inputs.mode == 'deploy' && needs.build-deploy-release.outputs.artifact_id || needs.build-release.outputs.artifact_id }}",
        "PUBLISHED_ARTIFACT_DIGEST: ${{ inputs.mode == 'deploy' && needs.build-deploy-release.outputs.artifact_digest || needs.build-release.outputs.artifact_digest }}",
        "PUBLISHED_ARTIFACT_ID",
        "PUBLISHED_ARTIFACT_DIGEST",
        "sha256sum -c",
        "RELEASE.provenance.json",
        "source_git_commit",
        "artifact_sha256",
    ):
        if marker not in production:
            issues.append(f"production deploy must verify exact published artifact field: {marker}")

    allowed_secret_steps = {
        "Validate deployment secrets": {"PROD_SSH_HOST", "PROD_SSH_USER", "PROD_SSH_KEY"},
        "Configure SSH": {"PROD_SSH_HOST", "PROD_SSH_KEY"},
        "Verify SSH connection": {"PROD_SSH_HOST", "PROD_SSH_USER"},
        "Revalidate host-tools contract before production side effects": {"PROD_SSH_HOST", "PROD_SSH_USER"},
        "Upload verified CI artifact": {"PROD_SSH_HOST", "PROD_SSH_USER"},
        "Run production preflight or deployment": {"PROD_SSH_HOST", "PROD_SSH_USER"},
    }
    for step in _workflow_step_blocks(production):
        name_match = re.search(r"^      - name:\s*(.*?)\s*$", step, re.MULTILINE)
        name = "" if name_match is None else name_match.group(1)
        secret_names = set(re.findall(r"PROD_SSH_(?:HOST|USER|KEY)", step))
        other_secret_names = {
            secret
            for secret in _production_job_secret_names(step)
            if not secret.startswith("PROD_SSH_")
        }
        if other_secret_names:
            issues.append(
                f"production step {name or '<unnamed>'} receives unapproved secrets: "
                + ", ".join(sorted(other_secret_names))
            )
        if not secret_names:
            continue
        allowed = allowed_secret_steps.get(name)
        if allowed is None:
            issues.append(
                f"production step {name or '<unnamed>'} must not receive production SSH secrets"
            )
            continue
        unexpected = sorted(secret_names - allowed)
        if unexpected:
            issues.append(
                f"production step {name} receives unnecessary SSH secrets: {', '.join(unexpected)}"
            )

    return issues


BACKEND_CI_INSTALL_BUFFER_SECONDS = 600


def _normalise_requirement_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


_CI_REQUIREMENT_INCLUDE_RE = re.compile(
    r"^(?:-r|--requirement)\s+(?P<path>[^\s#]+)"
)
_CI_LOCK_LINE_RE = re.compile(
    r"(?P<name>[A-Za-z0-9_.-]+)=="
    r"(?P<version>[A-Za-z0-9][A-Za-z0-9_.+!-]*)"
    r" --hash=sha256:[0-9a-f]{64}"
)


def _ci_display_path(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _ci_requirement_input_paths(issues: list[str]) -> list[Path]:
    """Resolve every nested -r input, rejecting escapes and symlinks."""

    paths: list[Path] = []
    seen: set[Path] = set()
    pending = [CI_REQUIREMENTS_INPUT]
    while pending:
        path = pending.pop(0)
        if path.is_symlink() or not path.is_file():
            issues.append(
                f"CI requirement input is missing or a symlink: {_ci_display_path(path)}"
            )
            continue
        resolved = path.resolve()
        try:
            resolved.relative_to(PLATFORM_ROOT)
        except ValueError:
            issues.append(
                f"CI requirement include escapes platform root: {_ci_display_path(path)}"
            )
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        paths.append(resolved)
        try:
            lines = resolved.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            issues.append(f"CI dependency input is unreadable: {resolved.name}: {exc}")
            continue
        for raw_line in lines:
            match = _CI_REQUIREMENT_INCLUDE_RE.match(raw_line.strip())
            if match:
                pending.append(resolved.parent / match.group("path"))
    return sorted(paths)


def _ci_file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, UnicodeError):
        return None


def _ci_dependency_issues(security_text: str) -> list[str]:
    """Keep every non-editable Python CI job on the hashed lock contract."""

    issues: list[str] = []
    for path, label in (
        (CI_REQUIREMENTS_INPUT, "CI requirement input"),
        (CI_REQUIREMENTS_LOCK, "CI requirement lock"),
        (CI_REQUIREMENTS_LOCKER, "CI toolchain lock"),
        (CI_REQUIREMENTS_METADATA, "CI lock metadata"),
        (CI_INSTALLER, "CI dependency installer"),
        (CI_LOCK_GENERATOR, "CI lock generator"),
        (CI_PIP_ENV, "CI pip environment wrapper"),
    ):
        if not path.is_file() or path.is_symlink():
            issues.append(f"{label} is missing or a symlink: {path.relative_to(REPO_ROOT)}")

    input_paths = _ci_requirement_input_paths(issues)
    if CI_REQUIREMENTS_INPUT.is_file() and not CI_REQUIREMENTS_INPUT.is_symlink():
        input_text = CI_REQUIREMENTS_INPUT.read_text(encoding="utf-8")
        for marker in (
            "-r requirements-platform.txt",
            "-r requirements-quality.txt",
            "setuptools==84.1.0",
            "wheel==0.48.0",
        ):
            if marker not in input_text:
                issues.append(f"CI requirement input is missing marker: {marker}")
    direct_pins: dict[str, str] = {}
    for path in input_paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            issues.append(f"CI dependency input is unreadable: {path.name}: {exc}")
            continue
        for raw_line in lines:
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            if _CI_REQUIREMENT_INCLUDE_RE.match(line):
                continue
            match = re.fullmatch(
                r"(?P<name>[A-Za-z0-9_.-]+)(?:\[[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*\])?"
                r"==(?P<version>[A-Za-z0-9][A-Za-z0-9_.+!-]*)",
                line,
            )
            if match is None:
                issues.append(f"CI dependency input is not an exact pin: {path.name}: {line}")
                continue
            name = _normalise_requirement_name(match.group("name"))
            if name in direct_pins:
                issues.append(f"CI dependency inputs duplicate package: {name}")
            direct_pins[name] = match.group("version")
    for name, version in {"setuptools": "84.1.0", "wheel": "0.48.0"}.items():
        if direct_pins.get(name) != version:
            issues.append(f"CI requirement input must pin {name}=={version}")

    lock_pins: dict[str, str] = {}
    if CI_REQUIREMENTS_LOCK.is_file() and not CI_REQUIREMENTS_LOCK.is_symlink():
        try:
            lock_lines = CI_REQUIREMENTS_LOCK.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            issues.append(f"CI requirement lock is unreadable: {exc}")
            lock_lines = []
        if lock_lines != sorted(lock_lines):
            issues.append("CI requirement lock is not canonically sorted")
        for line in lock_lines:
            match = _CI_LOCK_LINE_RE.fullmatch(line)
            if match is None:
                issues.append("CI requirement lock must hash every exact package pin")
                continue
            name = _normalise_requirement_name(match.group("name"))
            if name in lock_pins:
                issues.append(f"CI requirement lock contains duplicate package: {name}")
            lock_pins[name] = match.group("version")
    for name, version in direct_pins.items():
        if lock_pins.get(name) != version:
            issues.append(f"CI requirement lock omits or changes direct pin: {name}")
    for name in ("pip", "setuptools", "wheel"):
        if name not in lock_pins:
            issues.append(f"CI requirement lock omits bootstrap package: {name}")

    locker_pins: dict[str, str] = {}
    if CI_REQUIREMENTS_LOCKER.is_file() and not CI_REQUIREMENTS_LOCKER.is_symlink():
        try:
            locker_lines = CI_REQUIREMENTS_LOCKER.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            issues.append(f"CI toolchain lock is unreadable: {exc}")
            locker_lines = []
        if locker_lines != sorted(locker_lines):
            issues.append("CI toolchain lock is not canonically sorted")
        for line in locker_lines:
            match = _CI_LOCK_LINE_RE.fullmatch(line)
            if match is None:
                issues.append("CI toolchain lock must hash every exact package pin")
                continue
            name = _normalise_requirement_name(match.group("name"))
            if name in locker_pins:
                issues.append(f"CI toolchain lock contains duplicate package: {name}")
            locker_pins[name] = match.group("version")
    expected_locker = {
        "build": "1.6.1",
        "click": "8.5.0",
        "packaging": "26.3",
        "pip-tools": "7.6.1",
        "pip": "26.2.1",
        "pyproject-hooks": "1.2.0",
        "setuptools": "84.1.0",
        "wheel": "0.48.0",
    }
    for name, version in expected_locker.items():
        if locker_pins.get(_normalise_requirement_name(name)) != version:
            issues.append(f"CI toolchain lock omits or changes {name}=={version}")

    if CI_REQUIREMENTS_METADATA.is_file() and not CI_REQUIREMENTS_METADATA.is_symlink():
        try:
            metadata = json.loads(CI_REQUIREMENTS_METADATA.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            issues.append(f"CI lock metadata is unreadable: {exc}")
            metadata = {}
        expected_input_files = [
            {
                "path": str(path.relative_to(PLATFORM_ROOT)),
                "sha256": _ci_file_sha256(path),
            }
            for path in input_paths
        ]
        if metadata.get("schema") != 1:
            issues.append("CI lock metadata schema must be 1")
        if metadata.get("target") != {
            "architecture": "x86_64",
            "platform": "linux",
            "python": "3.12",
        }:
            issues.append("CI lock metadata target does not match the runner contract")
        if metadata.get("index_url") != "https://pypi.org/simple":
            issues.append("CI lock metadata must use the canonical PyPI index")
        if metadata.get("input_files") != expected_input_files:
            issues.append("CI lock metadata input closure is stale or incomplete")
        if metadata.get("lock_file") != "requirements-ci.lock.txt":
            issues.append("CI lock metadata names the wrong CI lock")
        if metadata.get("lock_sha256") != _ci_file_sha256(CI_REQUIREMENTS_LOCK):
            issues.append("CI lock metadata digest does not match the CI lock")
        if metadata.get("toolchain_lock_file") != "requirements-ci-locker.lock.txt":
            issues.append("CI lock metadata names the wrong toolchain lock")
        if metadata.get("toolchain_lock_sha256") != _ci_file_sha256(CI_REQUIREMENTS_LOCKER):
            issues.append("CI lock metadata toolchain digest is stale")
        if metadata.get("toolchain") != {
            "pip": "26.2.1",
            "pip-tools": "7.6.1",
            "setuptools": "84.1.0",
            "wheel": "0.48.0",
        }:
            issues.append("CI lock metadata toolchain versions are not pinned")
        if metadata.get("freshness_policy") != {
            "default": "reuse-existing-locked-versions",
            "update": "explicit --update required for newer resolution",
            "targeted_update": (
                "explicit --upgrade-package NAME==VERSION; preserve every other locked pin"
            ),
        }:
            issues.append("CI lock metadata freshness policy is missing or changed")

    if CI_INSTALLER.is_file() and not CI_INSTALLER.is_symlink():
        installer_text = CI_INSTALLER.read_text(encoding="utf-8")
        for marker in (
            "requirements-ci.lock.txt",
            "--require-hashes",
            "--isolated",
            "--only-binary=:all:",
            "--index-url https://pypi.org/simple",
            "platform_ci_pip_env.sh",
            "pip check",
        ):
            if marker not in installer_text:
                issues.append(f"CI dependency installer is missing lock marker: {marker}")
        for marker in ("requirements-platform.txt", "requirements-quality.txt"):
            if marker in installer_text:
                issues.append(f"CI dependency installer must not resolve input file: {marker}")

    if CI_LOCK_GENERATOR.is_file() and not CI_LOCK_GENERATOR.is_symlink():
        generator_text = CI_LOCK_GENERATOR.read_text(encoding="utf-8")
        for marker in (
            "requirements-ci.in",
            "requirements-ci.lock.txt",
            "requirements-ci-locker.lock.txt",
            "requirements-ci.lock.meta.json",
            "--generate-hashes",
            "--only-binary=:all:",
            "--isolated",
            "--constraint",
            "--update",
            "--upgrade-package",
            "tests/support/platform_ci_lock_update.py",
            "platform_ci_pip_env.sh",
        ):
            if marker not in generator_text:
                issues.append(f"CI lock generator is missing marker: {marker}")
        if "PLATFORM_PIP_COMPILE" in generator_text:
            issues.append("CI lock generator must not use an ambient pip-compile path")

    if CI_PIP_ENV.is_file() and not CI_PIP_ENV.is_symlink():
        pip_env_text = CI_PIP_ENV.read_text(encoding="utf-8")
        for marker in ("env -i", "PIP_CONFIG_FILE=/dev/null", "PATH=/usr/bin:/bin"):
            if marker not in pip_env_text:
                issues.append(f"CI pip environment wrapper is missing marker: {marker}")

    job_blocks = {
        match.group("job_id"): match.group("body")
        for match in re.finditer(
            r"^  (?P<job_id>[A-Za-z0-9_-]+):\n"
            r"(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            security_text,
            re.MULTILINE | re.DOTALL,
        )
    }
    setup_python_jobs = {
        job_id: block
        for job_id, block in job_blocks.items()
        if _SETUP_PYTHON_USE_RE.search(block) and job_id != "release-runtime-real"
    }
    if not setup_python_jobs:
        issues.append("platform-security.yml must contain a Python setup job")
    for job_id, block in sorted(setup_python_jobs.items()):
        steps = _workflow_step_blocks(block)
        setup_steps = tuple(
            step
            for step in steps
            if _SETUP_PYTHON_USE_RE.search(step)
        )
        if len(setup_steps) != 1:
            issues.append(f"Python CI job {job_id} must have exactly one setup-python step")
            setup_step = ""
        else:
            setup_step = setup_steps[0]
        installer_steps = tuple(
            step
            for step in steps
            if re.search(
                r"^\s*run:\s*platform/tools/platform_install_ci_python\.sh\s*$",
                step,
                re.MULTILINE,
            )
        )
        if len(installer_steps) != 1:
            issues.append(f"Python CI job {job_id} must invoke the canonical installer exactly once")
        if len(re.findall(r'^\s+python-version:\s*"3\.12"\s*$', setup_step, re.MULTILINE)) != 1:
            issues.append(f"Python CI job {job_id} must use the Python 3.12 lock target")
        if len(re.findall(r"^\s+cache:\s*pip\s*$", setup_step, re.MULTILINE)) != 1:
            issues.append(f"Python CI job {job_id} must enable the pip cache")
        if len(
            re.findall(
                r"^\s+cache-dependency-path:\s*platform/requirements-ci\.lock\.txt\s*$",
                setup_step,
                re.MULTILINE,
            )
        ) != 1:
            issues.append(f"Python CI job {job_id} cache must use the CI lock digest")
        for marker in (
            "requirements-platform.txt",
            "requirements-quality.txt",
            "requirements-platform.lock.txt",
            "pip install",
            "python -m pip install",
            "python -m venv platform/.venv_platform",
        ):
            if marker in block:
                issues.append(f"Python CI job {job_id} must not contain direct dependency path/installer: {marker}")
    return issues


def _backend_timeout_budget_issues(blocks: dict[str, str]) -> list[str]:
    """Require job deadlines to cover sequential tests plus setup overhead."""

    contour_jobs = {
        "backend-static": (
            "backend-unit",
            "backend-tool-contract",
            "performance-contract",
        ),
        "backend-integration": ("backend-integration",),
        "backend-privileged": ("backend-privileged",),
    }
    budgets = {
        job_id: sum(CONTOUR_TIMEOUT_SECONDS[item] for item in contours)
        + BACKEND_CI_INSTALL_BUFFER_SECONDS
        for job_id, contours in contour_jobs.items()
    }
    budgets["verification-contract"] = (
        2 * CONTOUR_TIMEOUT_SECONDS[VERIFICATION_CONTOUR]
        + BACKEND_CI_INSTALL_BUFFER_SECONDS
    )
    issues: list[str] = []
    for job_id, seconds in budgets.items():
        block = blocks.get(job_id, "")
        match = re.search(r"^    timeout-minutes:\s*(\d+)\s*$", block, re.MULTILINE)
        if match is None:
            issues.append(f"{job_id} must declare an explicit timeout-minutes budget")
            continue
        actual_minutes = int(match.group(1))
        required_minutes = (seconds + 59) // 60
        if actual_minutes < required_minutes:
            issues.append(
                f"{job_id} timeout {actual_minutes}m is below required {required_minutes}m "
                f"({seconds}s contour/setup budget)"
            )
    return issues


def _migration_contract_issues(security_text: str) -> list[str]:
    """Keep the bounded migration scenario and its full CI route executable."""

    issues: list[str] = []
    migration = _workflow_job_block(security_text, "migration")
    if not migration:
        return ["platform-security.yml is missing migration job"]
    migration_needs = _workflow_job_needs(migration)
    if "classifier" not in migration_needs:
        issues.append("migration job must depend on classifier")
    if "contains(fromJSON(needs.classifier.outputs.expected_gates), 'migration')" not in migration:
        issues.append("migration job must follow classifier expected_gates")
    if "baseline-runtime-guard" in migration_needs and (
        "inputs.proof_mode != 'baseline-runtime'" not in migration
        or "inputs.proof_mode == 'baseline-runtime'" in migration
    ):
        issues.append("migration job must skip the baseline proof lane")
    if "continue-on-error" in migration or re.search(
        r"^\s{4,}retries?\s*:", migration, re.IGNORECASE | re.MULTILINE
    ):
        issues.append("migration job must not mask or retry the migration scenario")
    timeout = re.search(r"^    timeout-minutes:\s*(\d+)\s*$", migration, re.MULTILINE)
    if timeout is None or int(timeout.group(1)) != 5:
        issues.append("migration job must retain the five-minute hard deadline")
    if migration.count("platform_verify.py migration") != 1:
        issues.append("migration job must invoke the canonical migration gate exactly once")
    for marker in (
        "PLATFORM_DATABASE_URL: postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/platformdb_test",
        "PLATFORM_DB_SCHEMA: platform",
        "image: postgres:16",
    ):
        if marker not in migration:
            issues.append(f"migration job is missing its disposable target marker: {marker}")
    integration = _workflow_job_block(security_text, "backend-integration")
    if (
        "/usr/bin/timeout --foreground --signal=TERM --kill-after=10s 180s" not in integration
        or ".venv_platform/bin/python -m alembic upgrade head" not in integration
    ):
        issues.append(
            "backend-integration Alembic bootstrap must use the 180-second timeout contract"
        )

    scenario_path = PLATFORM_ROOT / "tools" / "platform_migration_scenario.py"
    support_path = PLATFORM_ROOT / "tools" / "platform_migration_support.py"
    verify_path = PLATFORM_ROOT / "tools" / "platform_verify.py"
    try:
        scenario = scenario_path.read_text(encoding="utf-8")
        support = support_path.read_text(encoding="utf-8")
        verify = verify_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return [f"migration contract source is unreadable: {exc}"]
    if "HEAD_REVISION" in scenario:
        issues.append("migration scenario must not hardcode HEAD_REVISION")
    if f"MIGRATION_SUBPROCESS_TIMEOUT_SECONDS = {MIGRATION_SUBPROCESS_TIMEOUT_SECONDS:g}.0" not in support:
        issues.append("migration support must define the 180-second subprocess timeout")
    for marker in ("MigrationCommandTimeout", "MigrationCommandError", "run_migration_subprocess"):
        if marker not in scenario and marker not in support:
            issues.append(f"migration timeout contract is missing {marker}")
    if "timeout_seconds=MIGRATION_SUBPROCESS_TIMEOUT_SECONDS" not in scenario:
        issues.append(
            "migration timeout contract is missing timeout_seconds=MIGRATION_SUBPROCESS_TIMEOUT_SECONDS"
        )
    if 'operation == "current"' not in scenario or 'command.append("--check-heads")' not in scenario:
        issues.append("migration scenario must run Alembic current --check-heads")
    for marker in (
        "information_schema.tables",
        "information_schema.columns",
        "pg_catalog.pg_index",
        "indisvalid",
        "indisready",
        "indislive",
    ):
        if marker not in scenario:
            issues.append(f"migration scenario schema invariant is missing {marker}")
    for marker in (
        "IRREVERSIBLE_REVISION = \"20260829_0046\"",
        "select_reversible_range()",
        "operation=\"downgrade\"",
        "validate_disposable_migration_target",
    ):
        if marker not in scenario:
            issues.append(f"migration scenario safety contract is missing {marker}")
    if "downgrade is an irreversible no-op" not in support:
        issues.append("migration support must reject no-op downgrade candidates")
    if "timeout_seconds=MIGRATION_SUBPROCESS_TIMEOUT_SECONDS" not in verify:
        issues.append("canonical migration gate must apply the 180-second timeout")

    # These representative migration/tool/test/workflow paths must all remain
    # on the complete route.  A packaging-only path may be non-deployable, but
    # it may never become docs-only or another reduced gate set.
    from tools.platform_ci_classifier import classify

    route_paths = (
        "platform/alembic/env.py",
        "platform/alembic/versions/20260913_0053_tournament_list_read_model_retry.py",
        "platform/tools/platform_migration_scenario.py",
        "platform/tools/platform_migration_support.py",
        "platform/tools/platform_verify.py",
        "platform/tests/test_platform_verification_contract.py",
        ".github/workflows/platform-security.yml",
    )
    for path in route_paths:
        manifest = classify(
            [path],
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        if manifest["class"] != "full" or tuple(manifest["expected_gates"]) != tuple(FULL_GATE_IDS):
            issues.append(f"classifier reduced migration route for {path}")
        if manifest["fallback"]:
            issues.append(f"classifier unexpectedly fell back for known migration route {path}")
    return issues


def _backend_workflow_issues(security_text: str) -> list[str]:
    """Check the backend DAG without executing any CI jobs."""

    issues: list[str] = []
    execution_text = security_text
    expected_jobs = {
        "backend-static": ("backend-unit", "backend-tool-contract", "performance-contract"),
        "backend-integration": ("backend-integration",),
        "backend-privileged": ("backend-privileged",),
        "backend": (),
    }
    blocks = {
        job_id: _workflow_job_block(execution_text, job_id)
        for job_id in expected_jobs
    }
    for job_id, contours in expected_jobs.items():
        block = blocks[job_id]
        if not block:
            issues.append(f"platform-security.yml is missing backend job {job_id}")
            continue
        dependencies = _workflow_job_needs(block)
        if job_id != "backend" and "classifier" not in dependencies:
            issues.append(f"backend job {job_id} must depend on classifier")
        if "continue-on-error" in block:
            issues.append(f"backend job {job_id} must not continue on error")
        if re.search(r"\|\|\s*(?:true|:)(?:\s|$)", block):
            issues.append(f"backend job {job_id} must not mask a component failure")
        if re.search(r"^\s*continue\s*$", block, re.MULTILINE):
            issues.append(f"backend job {job_id} must not continue past a component failure")
        if re.search(r"^\s{4,}retries?\s*:", block, re.IGNORECASE | re.MULTILINE):
            issues.append(f"backend job {job_id} must not retry component execution")
        for contour in contours:
            if extract_gate_invocations(block).count(contour) != 1:
                issues.append(
                    f"backend job {job_id} must invoke {contour} exactly once"
                )
        if job_id != "backend":
            if "contains(fromJSON(needs.classifier.outputs.expected_gates), 'backend')" not in block:
                issues.append(f"backend job {job_id} must follow classifier expected_gates")
        if "baseline-runtime-guard" in dependencies and (
            "inputs.proof_mode != 'baseline-runtime'" not in block
            or "inputs.proof_mode == 'baseline-runtime'" in block
        ):
            issues.append(f"backend job {job_id} must skip the baseline proof lane")

    static = blocks["backend-static"]
    integration = blocks["backend-integration"]
    privileged = blocks["backend-privileged"]
    aggregate = blocks["backend"]
    if "services:" in static:
        issues.append("DB-free backend-static job must not declare services")
    if "services:" not in integration or "postgres:" not in integration or "redis:" not in integration:
        issues.append("backend-integration must declare PostgreSQL and Redis services")

    def service_names(block: str) -> set[str]:
        lines = block.splitlines()
        for index, line in enumerate(lines):
            if line.strip() != "services:" or len(line) - len(line.lstrip()) != 4:
                continue
            names: set[str] = set()
            for service_line in lines[index + 1 :]:
                if not service_line.strip():
                    continue
                indent = len(service_line) - len(service_line.lstrip())
                if indent <= 4:
                    break
                if indent == 6:
                    match = re.fullmatch(r"([A-Za-z0-9_-]+):\s*", service_line.strip())
                    if match is not None:
                        names.add(match.group(1))
            return names
        return set()

    privileged_services = service_names(privileged)
    if privileged_services != {"redis"}:
        issues.append("backend-privileged must declare only its isolated Redis service")
    for marker in (
        "id -u",
        "Pillow",
        "/usr/bin/runuser",
        "/usr/bin/setpriv",
        "oldsparky-media",
    ):
        if marker not in privileged:
            issues.append(f"backend-privileged preflight is missing {marker}")
    if "PLATFORM_SECRET_KEY: example-ci-privileged-test-secret-no-production-credentials" not in privileged:
        issues.append("backend-privileged must use a non-production test secret")
    if "secrets." in privileged:
        issues.append("backend-privileged must not receive production credentials")
    if (
        "fail-fast: false" not in privileged
        or "shard: [recovery-first, recovery-second, rollback-restore, remaining]" not in privileged
    ):
        issues.append("backend-privileged must run all four isolated catalog shards")
    if "--shard '$BACKEND_PRIVILEGED_SHARD'" not in privileged:
        issues.append("backend-privileged must bind execution to its matrix shard")
    if "platform/ci-backend/backend-privileged-${{ matrix.shard }}" not in privileged:
        issues.append("backend-privileged must upload a shard-specific result artifact")
    if "--component-dir" not in aggregate:
        issues.append("backend aggregate must verify component artifacts with --component-dir")
    if "always()" not in aggregate:
        issues.append("backend aggregate must remain an always-run result verifier")
    for job_id in ("backend-static", "backend-integration", "backend-privileged"):
        if (
            re.search(
                r"actions/upload-artifact@[0-9a-f]{40}(?:\s|$)",
                blocks[job_id],
            ) is None
            or "if: ${{ always() }}" not in blocks[job_id]
        ):
            issues.append(f"backend job {job_id} must retain component results even on failure")
    if not all(
        component in aggregate
        for component in (
            "backend-static",
            "backend-integration",
            "backend-privileged",
        )
    ):
        issues.append("backend aggregate needs all backend component jobs")
    return issues


def host_tools_pin_verification_issues(security_text: str) -> list[str]:
    """Require an early exact-source pin check and explicit downstream gates."""

    issues: list[str] = []
    classifier_block = _workflow_job_block(security_text, "classifier")
    if (
        not classifier_block
        or "host_tools_c_bootstrap_only: ${{ steps.classify.outputs.host_tools_c_bootstrap_only }}"
        not in classifier_block
        or "host_tools_c_pr_only: ${{ steps.classify.outputs.host_tools_c_pr_only }}" not in classifier_block
        or "trusted_base_sha: ${{ steps.trusted_default.outputs.sha }}" not in classifier_block
    ):
        issues.append(
            "classifier must publish the trusted exact C bootstrap route as a job output"
        )
    block = _workflow_job_block(security_text, "host-tools-pin-preflight")
    if not block:
        return ["platform-security.yml is missing host-tools-pin-preflight"]
    checkout_steps = tuple(
        step for step in _workflow_step_blocks(block) if "actions/checkout@" in step
    )
    if len(checkout_steps) != 1:
        issues.append("host-tools-pin-preflight must have exactly one checkout")
    else:
        for marker, description in (
            ("ref: ${{ github.sha }}", "exact workflow SHA"),
            ("fetch-depth: 0", "full target history"),
            ("persist-credentials: false", "disabled checkout credentials"),
        ):
            if marker not in checkout_steps[0]:
                issues.append(f"host-tools-pin-preflight checkout must include {description}")
    resolver_steps = tuple(
        step for step in _workflow_step_blocks(block)
        if "platform_host_tools_pin.py resolve" in step
    )
    bootstrap_steps = tuple(
        step for step in _workflow_step_blocks(block)
        if "platform_host_tools_pin.py validate-c-bootstrap" in step
    )
    closed_route = (
        "needs.classifier.outputs.host_tools_c_bootstrap_only == 'true' && "
        "needs.classifier.outputs.class == 'full' && "
        "needs.classifier.outputs.reason == 'trusted candidate-packaging change requires full verification and is non-deployable' && "
        "needs.classifier.outputs.deployable == 'false' && "
        "needs.classifier.outputs.runtime_sensitive == 'false' && "
        "needs.classifier.outputs.fallback == 'false'"
    )
    candidate_route_predicate = "github.event_name == 'push' && github.ref == 'refs/heads/dev' && " + closed_route
    c_pr_predicate = (
        "github.event_name == 'pull_request' && github.repository == 'StrayForest/old_sparky' && "
        "github.event.pull_request.base.repo.full_name == 'StrayForest/old_sparky' && "
        "github.event.pull_request.head.repo.full_name == 'StrayForest/old_sparky' && "
        "github.event.pull_request.base.ref == 'dev' && "
        "needs.classifier.outputs.trusted_base_sha == github.event.pull_request.base.sha && "
        "needs.classifier.outputs.target_sha == github.sha && "
        "needs.classifier.outputs.host_tools_c_pr_only == 'true' && " + closed_route
    )
    proofs = [step for step in _workflow_step_blocks(block) if " validate-c-pr " in step]
    if len(proofs) != 1 or any(marker not in proofs[0].splitlines() for marker in (
        "        if: ${{ " + c_pr_predicate + " }}",
        "          TRUSTED_BASE: ${{ needs.classifier.outputs.trusted_base_sha }}",
        "          ROUTE_DIGEST: ${{ needs.classifier.outputs.digest }}",
        "          EXPECTED_GATES: ${{ needs.classifier.outputs.expected_gates }}",
        '            git show "$TRUSTED_BASE:platform/tools/$tool.py" > "$trusted/platform/tools/$tool.py"',
        '          /usr/bin/python3 -I -B "$trusted/platform/tools/platform_host_tools_candidate.py" validate-c-pr \\',
        '            --event "$GITHUB_EVENT_PATH" --source-root "$GITHUB_WORKSPACE" \\',
        '            --trusted-sha "$TRUSTED_BASE" --route-digest "$ROUTE_DIGEST"',
    )) or any(marker in proofs[0] for marker in ("GITHUB_OUTPUT", "GITHUB_ENV", "HOST_TOOLS_SHA", "pin_output")):
        issues.append("C PR proof must use the exact same-repository predicate and isolated trusted base verifier")
    if len(bootstrap_steps) != 1:
        issues.append("host-tools-pin-preflight must run the bounded C bootstrap validator exactly once")
    else:
        bootstrap = bootstrap_steps[0]
        bootstrap_markers = (
            ("name: Validate non-activating C source closure against immutable C2 pin", "named no-output C validator"),
            ("github.event_name == 'push'", "push-only C validation"),
            ("github.ref == 'refs/heads/dev'", "dev-only C validation"),
            ("needs.classifier.outputs.host_tools_c_bootstrap_only == 'true'", "exact trusted C bootstrap route"),
            ("needs.classifier.outputs.class == 'full'", "full C route"),
            ("needs.classifier.outputs.reason == 'trusted candidate-packaging change requires full verification and is non-deployable'", "candidate-packaging reason"),
            ("needs.classifier.outputs.deployable == 'false'", "nondeployable C route"),
            ("needs.classifier.outputs.runtime_sensitive == 'false'", "nonruntime C route"),
            ("needs.classifier.outputs.fallback == 'false'", "no-fallback C route"),
            ("platform_host_tools_pin.py validate-c-bootstrap", "no-output C validator entrypoint"),
            ('--before-sha "$BEFORE_SHA"', "exact push before SHA"),
            ('--target-sha "$TARGET_SHA"', "exact candidate target SHA"),
            ('--expected-gates "$EXPECTED_GATES"', "all required gate identities"),
        )
        for marker, description in bootstrap_markers:
            if marker not in bootstrap:
                issues.append(f"C bootstrap validator is missing {description}")
        bootstrap_condition = re.search(r"(?m)^        if: (.+)$", bootstrap)
        if (
            bootstrap_condition is None
            or bootstrap_condition.group(1) != "${{ " + candidate_route_predicate + " }}"
        ):
            issues.append(
                "C bootstrap validator must use the exact trusted C bootstrap dev-push predicate"
            )
        if (
            any(marker in bootstrap for marker in ("HOST_TOOLS_SHA", "host_tools_sha", "GITHUB_OUTPUT", "GITHUB_ENV", "pin_output"))
            or re.search(r">\s*(?:\"?\$|/)", bootstrap) is not None
        ):
            issues.append("C bootstrap validator must not emit activation or resolved-pin output")
    if len(resolver_steps) != 1:
        issues.append("host-tools-pin-preflight must run the canonical resolver exactly once")
    else:
        resolver = resolver_steps[0]
        for marker, description in (
            ("name: Resolve and verify canonical host-tools pin against full target history", "named resolver step"),
            ("/usr/bin/python3 platform/tools/platform_host_tools_pin.py resolve", "canonical resolver entrypoint"),
            ('--source-root "$GITHUB_WORKSPACE"', "checked-out target source"),
            ('--target-sha "$TARGET_SHA"', "TARGET_SHA"),
            ('--expected-repository "$EXPECTED_REPOSITORY"', "expected repository"),
            ('test "$EXPECTED_REPOSITORY" = "StrayForest/old_sparky"', "repository allow-list"),
            ("target_sha_re='^[0-9a-f]{40}$'", "full lowercase target SHA check"),
            ("test \"$(stat -c '%F:%h:%a' -- \"$pin_output\")\" = \"regular file:1:600\"", "private output metadata check"),
            ("test \"$(wc -l < \"$pin_output\" | tr -d ' ')\" = 1", "single-line output check"),
            ('[[ "$host_tools_sha" =~ ^[0-9a-f]{40}$ ]]', "host-tools SHA check"),
            ("trap 'rm -f -- \"$pin_output\"' EXIT", "resolver output cleanup"),
        ):
            if marker not in resolver:
                issues.append(f"host-tools-pin-preflight is missing {description}")
        resolver_condition = re.search(r"(?m)^        if: (.+)$", resolver)
        if (
            resolver_condition is None
            or resolver_condition.group(1) != "${{ !(" + candidate_route_predicate + ") && !(" + c_pr_predicate + ") }}"
        ):
            issues.append("strict host-tools resolver must remain active outside the exact C bootstrap route")
    if "secrets." in block or "environment:" in block:
        issues.append("host-tools-pin-preflight must not receive credentials or an environment")
    if "permissions:\n      contents: read" not in block or "id-token:" in block or "attestations:" in block:
        issues.append("host-tools-pin-preflight must have only contents: read permission")
    condition = re.search(r"(?m)^    if: (.+)$", block)
    if condition is None or any(
        marker not in condition.group(1)
        for marker in (
            "!cancelled()",
            "needs.classifier.result == 'success'",
            "needs.baseline-runtime-guard.result == 'success'",
            "docs-only",
            "out-of-scope",
            "web-pr-only",
            "full",
        )
    ):
        issues.append("host-tools-pin-preflight must preserve classified route and baseline guards")
    for job_id in (
        "verification-contract", "backend-static", "backend-integration",
        "backend-privileged", "python-quality", "security", "web-quality",
        "web-hermetic", "docs", "migration", "release-runtime", "release-runtime-real",
    ):
        job = _workflow_job_block(security_text, job_id)
        if not job:
            continue
        if "host-tools-pin-preflight" not in _workflow_job_needs(job):
            issues.append(f"{job_id} must depend on host-tools-pin-preflight")
        if "needs.host-tools-pin-preflight.result == 'success'" not in job:
            issues.append(f"{job_id} must explicitly require successful host-tools-pin-preflight")
    final = _workflow_job_block(security_text, "status-final")
    if "host-tools-pin-preflight" not in _workflow_job_needs(final):
        issues.append("status-final must account for host-tools-pin-preflight")
    if "needs.host-tools-pin-preflight.result" not in final:
        issues.append("status-final must publish the host-tools-pin-preflight result")
    return issues


def actionlint_workflow_issues(security_text: str) -> list[str]:
    """Require checksum-pinned actionlint with an offline verified attestation."""

    issues: list[str] = []
    block = _workflow_job_block(security_text, "verification-contract")
    if not block:
        return ["platform-security.yml is missing verification-contract"]
    if "runs-on: ubuntu-24.04" not in block:
        issues.append("verification-contract must use the supported Ubuntu 24.04 gh runner")
    installer_steps = tuple(
        step for step in _workflow_step_blocks(block)
        if "Install attested pinned actionlint in runner temp" in step
    )
    if len(installer_steps) != 1:
        issues.append("verification-contract must install pinned actionlint exactly once")
    else:
        installer = installer_steps[0]
        for marker, description in (
            ("RUNNER_TEMP/platform-actionlint-1.7.12", "private RUNNER_TEMP installation"),
            ("actionlint_1.7.12_linux_amd64.tar.gz", "pinned Linux archive"),
            ("8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8", "official archive SHA-256"),
            ("sha256sum --check --status", "checksum verification before extraction"),
            (
                "gh attestation verify --bundle .github/attestations/actionlint-1.7.12-linux-amd64.jsonl \\\n"
                "            --custom-trusted-root .github/attestations/sigstore-trusted-root.jsonl \\\n"
                "            --repo rhysd/actionlint \\\n"
                "            --signer-workflow rhysd/actionlint/.github/workflows/release.yaml \\\n"
                "            --source-ref refs/tags/v1.7.12",
                "pinned offline upstream release attestation identity",
            ),
            ("test \"$(\"$tool\" -version | head -n 1)\" = 1.7.12", "exact actionlint version check"),
            ("ACTIONLINT_BIN=", "pinned binary passed to canonical gate"),
        ):
            if marker not in installer:
                issues.append(f"verification-contract actionlint installer is missing {description}")
        if "GH_TOKEN" in installer:
            issues.append("verification-contract actionlint attestation verification must not use a network token")
        for marker, description, expected_digest in (
            (
                ".github/attestations/actionlint-1.7.12-linux-amd64.jsonl",
                "pinned public attestation bundle",
                "34ae24b586e445df6830ba852776c92d80c48c0fe21e7de114997c4314768e2d",
            ),
            (
                ".github/attestations/sigstore-trusted-root.jsonl",
                "pinned public Sigstore trusted root",
                "b751601b8a079b8cbacff365715fa4f4dd769f90aed105cf517debc3903fcd91",
            ),
        ):
            asset = PLATFORM_ROOT.parent / marker
            try:
                actual_digest = hashlib.sha256(asset.read_bytes()).hexdigest()
            except OSError:
                actual_digest = ""
            if actual_digest != expected_digest:
                issues.append(f"actionlint {description} is missing or has the wrong SHA-256")
        checksum_at = installer.find("sha256sum --check --status")
        attestation_at = installer.find("gh attestation verify --bundle ")
        extraction_at = installer.find("tar --extract --gzip")
        if not (0 <= checksum_at < attestation_at < extraction_at):
            issues.append(
                "verification-contract must checksum and attest the archive before extraction"
            )
    if "contents: read" not in block or "id-token:" in block or "attestations:" in block:
        issues.append("verification-contract must use read-only source permission without online identity")
    gate_source = (PLATFORM_ROOT / "tools" / "platform_verify.py").read_text(
        encoding="utf-8"
    )
    if '[sys.executable, _tool("platform_actionlint.py")]' not in gate_source:
        issues.append("verification-contract must execute the pinned actionlint wrapper")
    wrapper_source = (PLATFORM_ROOT / "tools" / "platform_actionlint.py").read_text(
        encoding="utf-8"
    )
    for marker, description in (
        ('"-shellcheck", "", "-pyflakes", ""', "disabled shellcheck/pyflakes integrations"),
        ("runner.environment", "runner-context fixture regression"),
        ('"*.yml"', "YAML workflow discovery"),
        ('"*.yaml"', "YAML workflow discovery"),
    ):
        if marker not in wrapper_source:
            issues.append(f"actionlint wrapper must retain {description}")
    actionlint_config_path = PLATFORM_ROOT.parent / ".github" / "actionlint.yaml"
    try:
        actionlint_config = actionlint_config_path.read_text(encoding="utf-8")
    except OSError:
        issues.append("actionlint must retain the narrow pinned-queue compatibility config")
    else:
        for filename in (
            "platform-live-launch.yml",
            "platform-live-user-qa.yml",
            "platform-postdeploy-live-qa.yml",
        ):
            if f".github/workflows/{filename}:" not in actionlint_config:
                issues.append(f"actionlint queue compatibility config is missing {filename}")
        exact_queue_pattern = 'unexpected key "queue" for "concurrency" section\\. expected one of "cancel-in-progress", "group"'
        if actionlint_config.count("ignore:") != 3:
            issues.append("actionlint queue compatibility config must contain exactly three path-scoped ignores")
        if actionlint_config.count(exact_queue_pattern) != 3:
            issues.append("actionlint queue compatibility config must match only its exact diagnostic")
    return issues


def release_runtime_workflow_issues(security_text: str) -> list[str]:
    """Keep fixture and trusted-dev release contours separate and fail-closed."""

    issues: list[str] = []
    fixture = _workflow_job_block(security_text, "release-runtime")
    real = _workflow_job_block(security_text, "release-runtime-real")
    if not fixture:
        issues.append("platform-security.yml is missing release-runtime fixture")
    if not real:
        issues.append("platform-security.yml is missing release-runtime-real")
    if not fixture or not real:
        return issues

    try:
        workflow_document = yaml.safe_load(security_text)
    except yaml.YAMLError:
        workflow_document = None
    jobs_document = (
        workflow_document.get("jobs")
        if isinstance(workflow_document, dict)
        else None
    )
    real_document = (
        jobs_document.get("release-runtime-real")
        if isinstance(jobs_document, dict)
        else None
    )
    if not isinstance(real_document, dict):
        real_steps: list[dict[str, object]] = []
        issues.append("release-runtime-real must parse as one bounded YAML job")
    else:
        if real_document.get("permissions") != {"contents": "read"}:
            issues.append("release-runtime-real must retain contents: read-only permissions")
        raw_steps = real_document.get("steps")
        if not isinstance(raw_steps, list) or not all(isinstance(step, dict) for step in raw_steps):
            real_steps = []
            issues.append("release-runtime-real must expose parseable ordered steps")
        else:
            real_steps = raw_steps

    if "name: Conditional release runtime fixture" not in fixture:
        issues.append("release-runtime must remain the fixture job")
    fixture_needs = _workflow_job_needs(fixture)
    if "classifier" not in fixture_needs:
        issues.append("release-runtime fixture must depend on classifier")
    if "host-tools-pin-preflight" not in fixture_needs or "needs.host-tools-pin-preflight.result == 'success'" not in fixture:
        issues.append("release-runtime fixture must require host-tools-pin-preflight")
    if "baseline-runtime-guard" in fixture_needs and (
        "inputs.proof_mode == 'baseline-runtime'" not in fixture
        or "needs.baseline-runtime-guard.result == 'success'" not in fixture
    ):
        issues.append("release-runtime fixture must gate the baseline proof lane")
    if "timeout-minutes: 15" not in fixture:
        issues.append("release-runtime fixture must retain a 15-minute timeout")
    if (
        "services:\n      redis:\n        image: redis:7\n        ports:\n"
        "          - 6379:6379\n        options: >-\n"
        '          --health-cmd="redis-cli ping"\n'
    ) not in fixture or "postgres:" in fixture:
        issues.append("release-runtime fixture must declare isolated Redis DB 15")
    if "permissions:\n      contents: read" not in fixture:
        issues.append("release-runtime fixture must have contents: read permissions")
    fixture_checkout = next(
        (step for step in _workflow_step_blocks(fixture) if "actions/checkout@" in step),
        "",
    )
    for marker, message in (
        ("ref: ${{ github.sha }}", "exact checkout SHA"),
        ("fetch-depth: 0", "full checkout history"),
        ("persist-credentials: false", "checkout credential isolation"),
    ):
        if marker not in fixture_checkout:
            issues.append(f"release-runtime fixture checkout must set {message}")
    if fixture.count("platform_verify.py release-runtime") != 1:
        issues.append("release-runtime fixture must invoke the canonical gate exactly once")
    if "platform_build_release.sh" in fixture or "RELEASE_RUNTIME_BUILD schema=1" in fixture:
        issues.append("release-runtime fixture must not run the full release builder")
    if "real-runtime" in fixture or "release-runtime-real" in fixture:
        issues.append("release-runtime fixture must not expose the real builder contour")

    if "name: Trusted dev immutable release runtime" not in real:
        issues.append("release-runtime-real must be named as the trusted-dev builder")
    real_needs = _workflow_job_needs(real)
    if "classifier" not in real_needs:
        issues.append("release-runtime-real must depend on classifier")
    if "host-tools-pin-preflight" not in real_needs or "needs.host-tools-pin-preflight.result == 'success'" not in real:
        issues.append("release-runtime-real must require host-tools-pin-preflight")
    if "timeout-minutes: 45" not in real:
        issues.append("release-runtime-real must retain a 45-minute job timeout")
    if "permissions:\n      contents: read" not in real:
        issues.append("release-runtime-real must have contents: read permissions")
    for marker, message in (
        ("github.event_name == 'push'", "push route condition"),
        (
            "(github.event_name == 'push' || github.event_name == 'workflow_dispatch') &&",
            "manual route condition",
        ),
        ("github.ref == 'refs/heads/dev'", "canonical dev ref condition"),
        ("github.event_name == 'pull_request'", "same-repository dev PR route condition"),
        ("github.event.pull_request.base.ref == 'dev'", "same-repository dev PR base ref"),
        (
            "github.event.pull_request.base.repo.full_name == github.repository",
            "same-repository dev PR base repository",
        ),
        (
            "github.event.pull_request.head.repo.full_name == github.repository",
            "same-repository dev PR head repository",
        ),
        ("parents != [target, base_sha, head_sha]", "same-repository dev PR merge-parent binding"),
        ("needs.classifier.outputs.runtime_sensitive == 'true'", "runtime-sensitive condition"),
        ("needs.classifier.outputs.fallback == 'true'", "fallback condition"),
    ):
        if marker not in real:
            issues.append(f"release-runtime-real is missing {message}")
    if "outputs.deployable" in real:
        issues.append("release-runtime-real must not repeat the ordinary deployable push build")
    if "baseline-runtime-guard" in real_needs and (
        "inputs.proof_mode == 'baseline-runtime'" not in real
        or "needs.baseline-runtime-guard.result == 'success'" not in real
    ):
        issues.append("release-runtime-real must gate the baseline proof lane")
    real_checkout = next(
        (step for step in _workflow_step_blocks(real) if "actions/checkout@" in step),
        "",
    )
    for marker, message in (
        ("ref: ${{ github.sha }}", "exact checkout SHA"),
        ("fetch-depth: 0", "full checkout history"),
        ("persist-credentials: false", "checkout credential isolation"),
    ):
        if marker not in real_checkout:
            issues.append(f"release-runtime-real checkout must set {message}")
    if "TARGET_SHA: ${{ github.sha }}" not in real:
        issues.append("release-runtime-real must bind the builder to the exact workflow SHA")
    real_step = next(
        (step for step in _workflow_step_blocks(real) if "id: real-runtime-build" in step),
        "",
    )
    if not real_step:
        issues.append("release-runtime-real must define the canonical builder step")
        return issues
    if "timeout-minutes: 40" not in real_step:
        issues.append("release-runtime-real builder step must have a fixed timeout")
    for marker, message in (
        ("actions/setup-python@", "trusted setup-python runtime source"),
        ('python-version: "3.12"', "Python 3.12 lock-target runtime"),
        ("Resolve trusted setup-python 3.12 for the root runtime build", "validated tool-cache interpreter"),
    ):
        if marker not in real:
            issues.append(f"release-runtime-real is missing {message}")
    for marker, message in (
        ('runtime_python_prefix="${PLATFORM_RELEASE_PYTHON%/bin/python3.12}"', "tool-cache source prefix"),
        ("platform_build_release.sh", "canonical release builder"),
        ("PLATFORM_RELEASE_OUTPUT_DIR=\"$release_output\"", "task-owned release output"),
        ("PLATFORM_WEB_NEXT_COMPRESSION=true", "canonical web compression mode"),
        ('root_python_prefix="$release_root/python-runtime"', "private runtime copy"),
        ('sudo -n /bin/chown -R root:root "$root_python_prefix"', "root-owned runtime copy"),
        ('sudo -n /usr/bin/chmod 0700 "$root_python_prefix"', "private runtime prefix mode"),
        ('find "$root_python_prefix" ! -type l -perm /022', "non-writable non-symlink runtime entries"),
        ("-exec /usr/bin/chmod go-w -- {} +", "private copy write-mode normalization"),
        ('LD_LIBRARY_PATH="$root_python_prefix/lib"', "protected Python shared-library path"),
        ("libpython3.12.so.1.0", "copied libpython resolution"),
        ("import ctypes, sqlite3, ssl", "clean-environment interpreter smoke"),
        ('runtime_symlink_targets="$(sudo -n /usr/bin/find', "contained runtime symlinks"),
        ('sys.prefix, sys.base_prefix, paths["stdlib"], paths["platstdlib"]', "contained runtime libraries"),
        ("failure_trust_check=python_realpath_containment", "safe runtime trust diagnostic"),
        ("trust_check=%s", "reported runtime trust predicate"),
        ('"$root_runtime_python" -m venv', "root-isolated Python environment"),
        ('LD_LIBRARY_PATH="${runtime_python%/bin/python3.12}/lib"', "builder protected library path"),
        ("platform_validate_release_artifact.py", "read-only artifact validation"),
        ("sha256sum -c", "checksum validation"),
        ("RELEASE.json", "release provenance validation"),
        ("platform_release_build_diagnostics.py", "bounded builder diagnostics parser"),
        ("RELEASE_RUNTIME_BUILD_DIAGNOSTIC", "bounded workflow diagnostic"),
        ("canonical_builder_rc", "canonical builder result capture"),
        ("parser_rc", "diagnostic parser result capture"),
        ("consistency", "builder marker/result consistency"),
        ("diagnostic_sanitizer", "diagnostic sanitizer failure route"),
        ('/usr/bin/install -o root -g root -m 0600 /dev/null "$build_log"', "root-only diagnostic log"),
        ('/usr/bin/install -o root -g root -m 0600 /dev/null "$marker_log"', "root-only marker stream"),
        ('--marker-log "$marker_log"', "dedicated marker-stream parser input"),
        ("min_free_bytes", "disk preflight"),
        ("disk_after_bytes", "post-cleanup disk check"),
        ("trap cleanup EXIT", "guaranteed cleanup"),
        ("mktemp -d", "task-owned temporary root"),
        ('/bin/rm -rf -- "$release_root"', "identity-checked cleanup"),
        ("RELEASE_RUNTIME_BUILD schema=1", "bounded build diagnostic"),
    ):
        if marker not in real_step:
            issues.append(f"release-runtime-real builder is missing {message}")
    if "sudo -n /usr/bin/env -i" not in real_step:
        issues.append("release-runtime-real builder must use root env isolation")
    if "platform_verify.py release-runtime" in real:
        issues.append("release-runtime-real must not run the fixture gate")
    if "tee" in real or 'cat "$build_log"' in real or '--log "$build_log"' in real or "BASH_COMMAND" in real:
        issues.append("release-runtime-real must not expose raw builder diagnostics")
    builder_path = PLATFORM_ROOT / "tools" / "platform_build_release.sh"
    try:
        builder_source = builder_path.read_text(encoding="utf-8")
    except OSError:
        builder_source = ""
    if "RELEASE_BUILD_PHASE" not in builder_source:
        issues.append("canonical release builder must emit machine-readable phases")
    if "secrets." in real or "PROD_SSH_" in real or "SSH_PRIVATE_KEY" in real:
        issues.append("release-runtime-real must not receive production credentials")
    upload_steps = [
        step for step in real_steps
        if isinstance(step.get("uses"), str)
        and step["uses"].startswith("actions/upload-artifact@")
    ]
    reuse_upload = {
        "name": "Upload canonical immutable release reuse input",
        "if": "${{ success() && github.event_name == 'push' && github.ref == 'refs/heads/dev' }}",
        "uses": "actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f",
        "with": {
            "name": "platform-release-reuse-${{ github.run_id }}-${{ github.run_attempt }}",
            "path": "\n".join((
                "${{ steps.real-runtime-build.outputs.reuse_archive_path }}",
                "${{ steps.real-runtime-build.outputs.reuse_checksum_path }}",
                "${{ steps.reuse-manifest.outputs.manifest_path }}",
            )) + "\n",
            "if-no-files-found": "error",
            "compression-level": 0,
            "retention-days": 14,
        },
    }
    projection_upload = {
        "name": "Upload evidence-only release size projection",
        "if": "${{ success() }}",
        "uses": "actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f",
        "with": {
            "name": "platform-release-size-${{ github.run_id }}-${{ github.run_attempt }}",
            "path": "${{ steps.real-runtime-build.outputs.projection_path }}",
            "if-no-files-found": "error",
            "retention-days": 14,
        },
    }
    if upload_steps != [reuse_upload, projection_upload]:
        issues.append(
            "release-runtime-real may publish only the exact dev-push release reuse input and size projection"
        )
    expected_reuse_step_order = (
        "Run canonical immutable release builder on trusted dev",
        "Create source-bound canonical release reuse manifest",
        "Upload canonical immutable release reuse input",
    )
    step_positions = {
        name: [index for index, step in enumerate(real_steps) if step.get("name") == name]
        for name in expected_reuse_step_order
    }
    if any(len(positions) != 1 for positions in step_positions.values()) or [
        positions[0] for positions in step_positions.values() if positions
    ] != sorted(positions[0] for positions in step_positions.values() if positions):
        issues.append(
            "release-runtime-real reuse upload must follow the unique canonical builder and manifest proof"
        )
    if any(step.get("name") == "Prove production-slug archive equivalence" for step in real_steps):
        issues.append("release-runtime-real must not repeat production-slug packaging or equivalence work")
    if any(
        marker in real
        for marker in (
            "platform-release-artifact-",
            "RELEASE.provenance.json",
            "gh release upload",
            "gh api",
            "/actions/artifacts",
            "attest-build-provenance",
            "attestations: write",
            "id-token: write",
            "statuses: write",
        )
    ):
        issues.append("release-runtime-real must not publish or attest any other artifact")
    if "GITHUB_WORKSPACE/platform/dist/releases" in real or "/root/old_sparky" in real:
        issues.append("release-runtime-real must use task-owned output, not production paths")
    if "platform_build_live_qa_runtime.py" in real_step:
        issues.append("release-runtime-real must call the full canonical builder, not a partial imitation")
    return issues


def host_tools_candidate_workflow_issues(workflow_text: str | None = None) -> list[str]:
    """Guard the default-branch-only, non-deployable host-tools handoff."""

    if workflow_text is None:
        try:
            workflow_text = CANDIDATE_HOST_TOOLS_WORKFLOW.read_text(encoding="utf-8")
        except OSError as exc:
            return [f"host-tools candidate workflow is unreadable: {exc}"]
    issues: list[str] = []
    if not re.search(r"^  workflow_run:\n", workflow_text, re.MULTILINE):
        issues.append("host-tools candidate workflow must use workflow_run")
    if re.search(r"^  (?:pull_request|pull_request_target|workflow_dispatch):", workflow_text, re.MULTILINE):
        issues.append("host-tools candidate workflow must not add a direct or target PR/manual trigger")
    for marker in (
        "workflows: [Platform security and build]",
        "types: [completed]",
        "cancel-in-progress: true",
        "github.ref == 'refs/heads/dev'",
        "github.event.workflow_run.event == 'pull_request'",
        "github.event.workflow_run.head_repository.full_name == 'StrayForest/old_sparky'",
        "github.event.workflow_run.workflow_id == 339062797",
        "github.event.workflow_run.path == '.github/workflows/platform-security.yml'",
        "github.event.workflow_run.name == 'Platform security and build'",
        "platform_host_tools_candidate.py",
        "platform_host_tools_pin.py resolve",
        "python3 -I -B trusted-dev/platform/tools/platform_host_tools_candidate.py",
        "python3 -I -B trusted-dev/platform/tools/platform_host_tools_pin.py",
        "python3 -I -B trusted-dev/platform/tools/platform_host_tools_bundle.py",
        "--source-root \"$GITHUB_WORKSPACE/candidate-data\"",
        "--summary-artifact-id",
        "--run-latest",
        "--merge-ref",
        "--commit",
        "--route-metadata",
        "--route-archive",
        "--route-artifact-id",
        "--expected-context",
        "--candidate-artifact-id",
        "verify-ancestry",
        "--source-head-sha",
        "--github-output \"$GITHUB_OUTPUT\"",
        "steps.eligibility.outputs.eligible == 'false'",
        "steps.eligibility.outputs.eligible == 'true'",
        "/attempts/$SECURITY_RUN_ATTEMPT/jobs?per_page=100&page=1",
        "Recheck PR, security run, attempt, and head before attestation",
        "Recheck PR, security run, attempt, and head before upload",
        "actions/attest-build-provenance@",
        "actions/upload-artifact@",
        "verify-evidence-upload",
        "overwrite: false",
        "retention-days: 30",
    ):
        if marker not in workflow_text:
            issues.append(f"host-tools candidate workflow is missing marker: {marker}")
    for forbidden in (
        "pull_request_target",
        "environment:",
        "secrets.",
        "actions: write",
        "contents: write",
        "statuses: write",
        "actions/setup-python@",
        "actions/cache@",
        "actions/download-artifact@",
        "python3 -I candidate-data/",
        "actions/runs/$SECURITY_RUN_ID/pull_requests",
        "actions/runs/$SECURITY_RUN_ID/jobs?filter=latest",
        "--pull-requests",
    ):
        if forbidden in workflow_text:
            issues.append(f"host-tools candidate workflow contains forbidden marker: {forbidden}")
    if re.search(
        r"python3\s+-I(?!\s+-B\b)[^\n]*trusted-dev/platform/tools/",
        workflow_text,
    ):
        issues.append("trusted host-tools candidate invocations must preserve isolated bytecode-free Python")
    artifact_zip_commands = host_tools_candidate_artifact_zip_curl_blocks(workflow_text)
    if len(artifact_zip_commands) != 4:
        issues.append(
            "host-tools candidate workflow must contain exactly four artifact ZIP download curl blocks"
        )
    for index, command in enumerate(artifact_zip_commands, start=1):
        for marker, description in (
            ("--location", "redirect following"),
            ("--fail-with-body", "HTTP failure handling"),
            ("--max-filesize", "bounded response size"),
            ("Authorization: Bearer $GH_TOKEN", "authorization"),
            ("X-GitHub-Api-Version: 2022-11-28", "API version"),
            ("--output", "output path"),
        ):
            if marker not in command:
                issues.append(
                    f"host-tools candidate artifact ZIP curl block {index} is missing {description}"
                )
        if "Accept: application/vnd.github+json" not in command:
            issues.append(
                f"host-tools candidate artifact ZIP curl block {index} must request application/vnd.github+json"
            )
        if "application/zip" in command:
            issues.append(
                f"host-tools candidate artifact ZIP curl block {index} must not request application/zip"
            )
    eligible_true = "if: ${{ steps.eligibility.outputs.eligible == 'true' }}"
    candidate_job = re.search(
        r"^  build-candidate:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
        workflow_text,
        re.MULTILINE | re.DOTALL,
    )
    candidate_steps = {
        match.group("name"): match.group(0)
        for match in (
            re.match(
                r"^      - name: (?P<name>[^\n]+)\n(?P<body>.*)",
                block,
                re.MULTILINE | re.DOTALL,
            )
            for block in _workflow_step_blocks(candidate_job.group("body"))
        )
        if match is not None
    } if candidate_job is not None else {}
    candidate_step_names = (
        re.findall(r"^      - name: (?P<name>[^\n]+)$", candidate_job.group("body"), re.MULTILINE)
        if candidate_job is not None
        else []
    )
    full_route = "steps.disposition.outputs.candidate == 'true'"
    source_only = "steps.security.outputs.c_pr_source_only"
    for step_name, condition in (
        ("Verify allowlisted completed-success jobs and closed final summary", full_route),
        ("Checkout exact PR head E as data only", full_route),
        ("Recheck the non-activating C source against the authenticated merge", full_route + " && " + source_only + " == 'true'"),
        ("Resolve C from E host_tools_pin with the trusted parser", full_route + " && " + source_only + " != 'true'"),
        ("Determine PR-introduced C eligibility", full_route + " && " + source_only + " != 'true'"),
    ):
        if "        if: ${{ " + condition + " }}" not in candidate_steps.get(step_name, "").splitlines():
            issues.append(f"host-tools candidate must preserve exact C proof and strict pin gates: {step_name}")
    proof = candidate_steps.get("Recheck the non-activating C source against the authenticated merge", "")
    if any(marker not in proof for marker in (
        'TRUSTED_BASE: ${{ steps.trusted.outputs.sha }}',
        'ROUTE_DIGEST: ${{ steps.security.outputs.route_digest }}',
        '/usr/bin/python3 -I -B trusted-dev/platform/tools/platform_host_tools_candidate.py validate-c-pr',
        '--context "$RUNNER_TEMP/platform-host-tools-context.json" --source-root "$GITHUB_WORKSPACE/candidate-data"',
        '--trusted-sha "$TRUSTED_BASE" --route-digest "$ROUTE_DIGEST"',
    )):
        issues.append("host-tools candidate must recheck the authenticated C source before finishing")
    for step_name in (
        "Build and verify deterministic existing host-tools bundle from T",
        "Recheck PR, security run, attempt, and head before attestation",
        "Attest exact inner host-tools ZIP",
        "Recheck PR, security run, attempt, and head before upload",
        "Upload exact candidate inner ZIP without overwrite",
        "Verify uploaded candidate artifact outer digest and metadata",
        "Upload closed candidate evidence without overwrite",
        "Verify uploaded evidence artifact envelope",
        "Publish exact candidate and evidence receipt",
    ):
        if eligible_true not in candidate_steps.get(step_name, ""):
            issues.append(f"host-tools candidate artifact step is not gated by eligibility: {step_name}")
    step_positions = {name: index for index, name in enumerate(candidate_step_names)}
    for before, after in (
        (
            "Recheck PR, security run, attempt, and head before attestation",
            "Attest exact inner host-tools ZIP",
        ),
        (
            "Recheck PR, security run, attempt, and head before upload",
            "Upload exact candidate inner ZIP without overwrite",
        ),
    ):
        if before in step_positions and after in step_positions and step_positions[before] >= step_positions[after]:
            issues.append(f"host-tools candidate workflow must recheck before {after}")
    if "id-token: write" not in workflow_text or "attestations: write" not in workflow_text:
        issues.append("host-tools candidate attestation permissions are missing")
    if "permissions:\n  contents: read\n  actions: read\n  pull-requests: read" not in workflow_text:
        issues.append("host-tools candidate workflow must have minimal read-only defaults")
    production_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in WORKFLOW_ROOT.glob("platform-production-*.y*ml")
    )
    for prefix in ("platform-host-tools-candidate-", "platform-host-tools-candidate-evidence-"):
        if prefix in production_text:
            issues.append(f"production workflows must not consume candidate artifact prefix: {prefix}")
    return issues


def expired_e_fallback_consumer_issues(
    *,
    workflow_text: str | None = None,
    materializer_text: str | None = None,
    fallback_text: str | None = None,
) -> list[str]:
    """Keep both expired-E consumers on their exact CLI handoff modes."""

    try:
        if workflow_text is None:
            workflow_text = (WORKFLOW_ROOT / "platform-production-deploy.yml").read_text(
                encoding="utf-8"
            )
        if materializer_text is None:
            materializer_text = (
                PLATFORM_ROOT / "tools/platform_candidate_baseline_materializer.sh"
            ).read_text(encoding="utf-8")
        if fallback_text is None:
            fallback_text = (
                PLATFORM_ROOT / "tools/platform_baseline_artifact_expiry_fallback.py"
            ).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ["expired E fallback consumer sources are unavailable"]

    issues: list[str] = []
    materializer_invocation = (
        '  /usr/bin/python3 -I -B "$GITHUB_WORKSPACE/target-source/platform/tools/'
        'platform_baseline_artifact_expiry_fallback.py" \\\n'
        '    --root "$root/expired-E-fallback" --active-json "$ACTIVE_BASELINE_JSON" '
        '--github-output "$GITHUB_OUTPUT"'
    )
    materializer_call_count = materializer_text.count(
        "platform_baseline_artifact_expiry_fallback.py"
    )
    if (
        materializer_call_count != 3
        or materializer_text.count(materializer_invocation) != materializer_call_count
    ):
        issues.append(
            "expired E materializer must bind all three fallback calls to active identity outputs"
        )

    sealer = _workflow_job_block(workflow_text, "seal-candidate-acceptance-inputs")
    materializer_step = next(
        (
            step
            for step in _workflow_step_blocks(sealer)
            if "name: Authenticate and materialize the original active baseline artifact"
            in step
        ),
        "",
    )
    if (
        not materializer_step
        or "platform_candidate_baseline_materializer.sh" not in materializer_step
        or "ACTIVE_BASELINE_JSON:" not in materializer_step
    ):
        issues.append(
            "expired E active-identity consumer must invoke the bound baseline materializer"
        )

    baseline_job = _workflow_job_block(workflow_text, "baseline-candidate-acceptance")
    identity_step = next(
        (
            step
            for step in _workflow_step_blocks(baseline_job)
            if "name: Revalidate original GitHub release artifact identities" in step
        ),
        "",
    )
    identity_requirements = (
        "ARCHIVE_ORIGINS: ${{ steps.handoff.outputs.origins_json }}",
        "BASELINE_ARCHIVE: ${{ steps.handoff.outputs.baseline_archive_path }}",
        'helper = Path("target-source/platform/tools/platform_baseline_artifact_expiry_fallback.py").resolve()',
        '["/usr/bin/python3", str(helper), "--root",',
        '"--archive", os.environ["BASELINE_ARCHIVE"], "--origins-json", origins_json',
        'if role == "baseline" and artifact_id == int("15339066072"):',
        'if role == "baseline" and value.get("expired") is True:',
        "verify_pinned_expiry_chain(role_code, sys.argv[1])",
    )
    if (
        not identity_step
        or any(requirement not in identity_step for requirement in identity_requirements)
        or identity_step.count("verify_pinned_expiry_chain(role_code, sys.argv[1])") != 2
        or '"--github-output"' in identity_step
    ):
        issues.append(
            "expired E archive consumer must retain its exact archive-and-origins mode"
        )

    active_branch = fallback_text.split("if args.active_json is not None:", 1)
    if len(active_branch) != 2:
        active_mode = ""
        archive_mode = ""
    else:
        modes = active_branch[1].split("\n        else:\n", 1)
        active_mode = modes[0]
        archive_mode = modes[1].split("\n        result = verify_expired_fallback", 1)[0] if len(modes) == 2 else ""
    output_bindings = (
        '("baseline_archive_path", result["archive_path"])',
        '("baseline_archive_sha256", E_INNER)',
        '("baseline_outer_artifact_id", E_ARTIFACT)',
        '("baseline_outer_artifact_digest", E_OUTER)',
        '("baseline_run_id", E_RUN)',
        '("baseline_run_attempt", E_ATTEMPT)',
        '("source_sha", E_SHA)',
        '("release_slug", E_SLUG)',
        '("release_json_sha256", E_RELEASE_JSON)',
    )
    if (
        "if args.github_output is None:" not in active_mode
        or "args.archive is not None or args.origins_json is not None" not in active_mode
        or "args.archive is None or args.origins_json is None or args.github_output is not None"
        not in archive_mode
        or any(binding not in fallback_text for binding in output_bindings)
    ):
        issues.append("expired E fallback CLI must keep its two closed output modes")
    return issues


def collect_issues() -> list[str]:
    workflow_size_issues = workflow_yaml_size_issues()
    if workflow_size_issues:
        return workflow_size_issues

    issues: list[str] = []

    issues.extend(expired_e_fallback_consumer_issues())
    issues.extend(f"action pin: {issue}" for issue in action_pin_issues())
    issues.extend(workflow_level_permission_issues())
    for workflow_path, workflow_text in _workflow_texts():
        if workflow_path in {SECURITY_WORKFLOW, PRODUCTION_WORKFLOW}:
            continue
        if re.search(r"^\s*(?:-\s*)?uses:\s*actions/checkout@", workflow_text, re.MULTILINE):
            issues.extend(
                _checkout_credential_issues(
                    str(workflow_path.relative_to(REPO_ROOT)),
                    workflow_text,
                )
            )
    issues.extend(host_tools_candidate_workflow_issues())

    if not SECURITY_WORKFLOW.is_file():
        issues.append("platform-security.yml is missing")
        return issues
    security_text = SECURITY_WORKFLOW.read_text(encoding="utf-8")
    issues.extend(security_status_permission_issues(security_text))
    if re.search(r"^\s{4}paths(?:-ignore)?:", security_text, re.MULTILINE):
        issues.append("platform-security.yml must not use top-level path filters")
    if "merge_group:" not in security_text:
        issues.append("platform-security.yml must run for merge_group")
    if "platform_ci_classifier.py" not in security_text:
        issues.append("platform-security.yml must invoke the canonical CI classifier")
    if "classifier-manifest.json" not in security_text:
        issues.append("platform-security.yml must publish the classifier manifest")
    if "if: ${{ always() }}" not in security_text:
        issues.append("platform-security.yml aggregate must run with always()")
    if "platform-ci-summary-" not in security_text:
        issues.append("platform-security.yml must publish a machine-readable summary")
    issues.extend(_checkout_credential_issues("platform-security.yml", security_text))
    issues.extend(_ci_dependency_issues(security_text))
    issues.extend(early_change_order_workflow_issues(security_text))
    invocations = extract_gate_invocations(security_text)
    missing = sorted(set(CI_GATE_IDS) - set(invocations))
    if missing:
        issues.append(f"CI does not invoke required canonical gates: {', '.join(missing)}")
    for gate_id in (*BACKEND_CONTOURS, BACKEND_AGGREGATE, VERIFICATION_CONTOUR):
        if invocations.count(gate_id) != 1:
            issues.append(
                f"CI must invoke catalog gate {gate_id} exactly once; "
                f"found {invocations.count(gate_id)}"
            )
    issues.extend(_backend_workflow_issues(security_text))
    for job_id, gate_id in (
        ("python-quality", "python-quality"),
        ("security", "security"),
        ("web-quality", "web-quality"),
        ("web-hermetic", "web-hermetic"),
        ("docs", "docs"),
    ):
        job = _workflow_job_block(security_text, job_id)
        if f"contains(fromJSON(needs.classifier.outputs.expected_gates), '{gate_id}')" not in job:
            issues.append(f"{job_id} must follow classifier expected_gates")
    issues.extend(_migration_contract_issues(security_text))
    issues.extend(host_tools_pin_verification_issues(security_text))
    issues.extend(actionlint_workflow_issues(security_text))
    issues.extend(release_runtime_workflow_issues(security_text))
    issues.extend(
        _backend_timeout_budget_issues(
            {
                job_id: _workflow_job_block(security_text, job_id)
                for job_id in (
                    "backend-static",
                    "backend-integration",
                    "backend-privileged",
                    "verification-contract",
                )
            }
        )
    )
    unknown = sorted(
        gate_id
    for path, text in _workflow_texts()
        for gate_id in extract_gate_invocations(text)
        if gate_id not in GATES_BY_ID
        and gate_id not in (*BACKEND_CONTOURS, BACKEND_AGGREGATE, VERIFICATION_CONTOUR)
        and gate_id != "ci"
    )
    if unknown:
        issues.append(f"workflows reference unknown canonical gates: {', '.join(unknown)}")

    for marker in DIRECT_CANONICAL_COMMANDS:
        if marker in security_text:
            issues.append(f"platform-security.yml directly defines canonical command: {marker}")
    for marker in FORBIDDEN_EXCLUSION_MARKERS:
        if marker in security_text:
            issues.append(f"platform-security.yml contains an exclusion bypass: {marker}")

    if LEGACY_MANIFEST.exists():
        issues.append("legacy test-suite-manifest.json must not be maintained beside the registry")

    catalog_cases = discover_test_cases()
    catalog_failures = catalog_issues(catalog_cases)
    if catalog_failures:
        issues.extend(f"backend catalog: {item}" for item in catalog_failures)
    backend_payload = backend_registry_payload()
    snapshot = backend_payload.get("snapshot", {})
    if not isinstance(snapshot, dict):
        issues.append("backend catalog snapshot metadata is missing")
    else:
        if snapshot.get("test_count") != len(catalog_cases):
            issues.append("backend catalog snapshot test count is stale")
        if snapshot.get("backend_test_count") != len(
            cases_for_contour(BACKEND_AGGREGATE, catalog_cases)
        ):
            issues.append("backend catalog aggregate count is stale")
    contour_payload = {
        item.get("id"): item
        for item in backend_payload.get("contours", [])
        if isinstance(item, dict)
    }
    for contour in BACKEND_CONTOURS:
        metadata = contour_payload.get(contour)
        expected_metadata = CONTOUR_METADATA.get(contour)
        if metadata is None or expected_metadata is None:
            issues.append(f"backend catalog metadata is missing for {contour}")
            continue
        for field, expected_value in expected_metadata.items():
            if metadata.get(field) != expected_value:
                issues.append(f"backend catalog metadata drift for {contour}: {field}")

    run_tests_path = PLATFORM_ROOT / "tools" / "platform_run_tests.sh"
    run_tests = run_tests_path.read_text(encoding="utf-8")
    actual_runner_invocation = re.compile(
        r"^exec\s+\"\$PLATFORM_PYTHON_BIN\"\s+tools/platform_test_runner\.py\s+\"\$@\"\s*$",
        re.MULTILINE,
    )
    if not actual_runner_invocation.search(run_tests):
        issues.append(
            "backend runner must execute platform_test_runner.py with the caller arguments"
        )
    if set(TEST_ENV_CONTOURS) != {BACKEND_AGGREGATE, *BACKEND_CONTOURS}:
        issues.append(
            "every backend contour must use the fail-closed test environment guard"
        )
    if "validate_test_resource_configuration" not in run_tests:
        issues.append(
            "platform_run_tests.sh must invoke the strict test resource validator"
        )
    try:
        runner_source = TEST_RUNNER.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        issues.append(f"catalog test runner is unreadable: {exc}")
    else:
        if not _runner_main_has_environment_guard(runner_source):
            issues.append(
                "catalog test runner main must execute the fail-closed test environment guard"
            )
        if "def validate_test_resource_configuration" not in runner_source:
            issues.append(
                "catalog test runner must define the strict pure test resource validator"
            )

    expected_backend_command = [
        str(run_tests_path),
        "--contour",
        "backend",
    ]
    if _backend_command(()) != expected_backend_command:
        issues.append(
            "backend registry must invoke platform_run_tests.sh with --contour backend"
        )
    for contour in BACKEND_CONTOURS:
        expected_command = [str(run_tests_path), "--contour", contour]
        if _backend_contour_command(contour, ()) != expected_command:
            issues.append(
                f"{contour} registry command must invoke platform_run_tests.sh with its contour"
            )

    verification_cases = cases_for_contour(VERIFICATION_CONTOUR, discover_test_cases())
    verification_ids = {case.test_id for case in verification_cases}
    classifier_ids = {
        case.test_id
        for case in verification_cases
        if case.module == "test_platform_ci_classifier"
    }
    if not classifier_ids:
        issues.append(
            "verification-contract catalog must own test_platform_ci_classifier IDs"
        )
    orchestrator_modules = {
        "test_platform_orchestrator",
        "test_platform_orchestrator_tasks",
        "test_platform_orchestrator_branches",
    }
    all_cases = discover_test_cases()
    orchestrator_cases = {
        case.module for case in all_cases if case.module in orchestrator_modules
    }
    orchestrator_tool_owned = all(
        case.contour == "backend-tool-contract"
        for case in all_cases if case.module in orchestrator_modules
    )
    if orchestrator_cases != orchestrator_modules or not orchestrator_tool_owned:
        issues.append(
            "verification-contract catalog must own all orchestrator contract test modules"
        )
    contract_command, verification_runner, candidate_fixture_contract = _verification_contract_commands()
    expected_contract_command = [sys.executable, "tools/platform_verify_contract.py"]
    expected_verification_runner = [
        sys.executable,
        str(Path(__file__).resolve().parent / "platform_test_runner.py"),
        "--contour",
        VERIFICATION_CONTOUR,
    ]
    expected_candidate_fixture_contract = [
        sys.executable,
        "-m",
        "tools.platform_candidate_qa_fixtures_contract",
    ]
    if contract_command != expected_contract_command:
        issues.append(
            "verification-contract must invoke its executable self-test command"
        )
    if candidate_fixture_contract != expected_candidate_fixture_contract:
        issues.append(
            "verification-contract must invoke the candidate QA fixture contract"
        )
    expected_classifier_count = int(EXPECTED_SNAPSHOT["verification_classifier_test_count"])
    expected_classifier_digest = str(
        EXPECTED_SNAPSHOT["verification_classifier_test_id_digest"]
    )
    if not verification_ids or len(classifier_ids) != expected_classifier_count:
        issues.append(
            "verification-contract catalog must include all "
            f"{expected_classifier_count} CI classifier test IDs"
        )
    classifier_digest = hashlib.sha256(
        "\n".join(sorted(classifier_ids)).encode("utf-8")
    ).hexdigest()
    if classifier_digest != expected_classifier_digest:
        issues.append("verification-contract CI classifier ID snapshot is stale")
    if verification_runner != expected_verification_runner:
        issues.append(
            "verification-contract must have an executable catalog runner invocation"
        )

    try:
        package = json.loads(WEB_PACKAGE.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        issues.append(f"web package metadata is unreadable: {exc}")
    else:
        scripts = package.get("scripts", {})
        hermetic = scripts.get("test:hermetic")
        if hermetic != "../../tools/platform_web_hermetic.sh":
            issues.append("web hermetic gate must use the single-build hermetic runner")
        if not isinstance(hermetic, str) or any(marker in hermetic for marker in FORBIDDEN_EXCLUSION_MARKERS):
            issues.append("web hermetic scripts contain an exclusion bypass")
        if isinstance(hermetic, str) and ".spec." in hermetic:
            issues.append("web hermetic gate names individual spec files")
        source_contract_script = scripts.get("test:source-contract")
        if not isinstance(source_contract_script, str) or "playwright.source-contract.config.ts" not in source_contract_script:
            issues.append("source-contract assertions must have a dedicated Playwright runner")
        expected_image_inventory_script = (
            "../../tools/platform_node.sh ./node_modules/@playwright/test/cli.js test "
            "--config=playwright.image-inventory.config.ts --project=webkit-mobile"
        )
        if scripts.get("test:image-inventory:webkit") != expected_image_inventory_script:
            issues.append(
                "image inventory regression must use the dedicated hermetic WebKit project"
            )

    try:
        web_config = WEB_PLAYWRIGHT_CONFIG.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        issues.append(f"web Playwright config is unreadable: {exc}")
    else:
        ignore_match = re.search(r"const sharedIgnoredSpecs = \[(.*?)\]", web_config, re.DOTALL)
        ignored_specs = (
            set(re.findall(r'"([^"]+\.spec\.ts)"', ignore_match.group(1)))
            if ignore_match
            else set()
        )
        expected_ignored_specs = {
            "auth-lifecycle-e2e.spec.ts",
            "frontend-audit-regressions.spec.ts",
            "live-launch.spec.ts",
            "live-user-journey.spec.ts",
            "tournament-participant-progressive.spec.ts",
        }
        if ignored_specs != expected_ignored_specs:
            issues.append(
                "web hermetic config must isolate source, live and participant specialized suites"
            )
        if re.search(r"retries:\s*process\.env\.CI", web_config):
            issues.append("web hermetic deterministic config must not retry CI failures")
        if "PLATFORM_WEB_HERMETIC_BUILD_DIR" not in web_config:
            issues.append("web hermetic config must support the prepared standalone build")
        if "trace: \"retain-on-failure\"" not in web_config:
            issues.append("web hermetic failures must retain traces with retries disabled")
        for project_name in ("desktop", "wide-1300", "tablet-820", "mobile-layout"):
            if f'name: "{project_name}"' not in web_config:
                issues.append(f"web hermetic project matrix is missing {project_name}")
        for spec_name in (
            "account-email-flow.spec.ts",
            "admin-progressive-tournaments.spec.ts",
            "bracket-manual-refresh.spec.ts",
            "info-server-boundary.spec.ts",
            "password-change-flow.spec.ts",
            "password-manager-auth-form.spec.ts",
            "password-reset-autofill.spec.ts",
            "ready-check-timer.spec.ts",
            "tournament-list-concurrency.spec.ts",
        ):
            if spec_name not in web_config:
                issues.append(f"desktop-only web regression is missing from project routing: {spec_name}")
        if "reuseExistingServer: true" in web_config:
            issues.append("web hermetic servers must not reuse an ambient process")
    try:
        participant_config = WEB_PARTICIPANT_CONFIG.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        issues.append(f"participant Playwright config is unreadable: {exc}")
    else:
        if "PLATFORM_WEB_HERMETIC_BUILD_DIR" not in participant_config:
            issues.append("participant hermetic config must consume the prepared build")
        if "apiPort = 3199" not in participant_config:
            issues.append("participant hermetic fixture must use the shared prepared-build API destination")

    try:
        image_inventory_config = WEB_IMAGE_INVENTORY_CONFIG.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        issues.append(f"image inventory Playwright config is unreadable: {exc}")
    else:
        for required in (
            'testDir: "./tests/image-inventory"',
            'testMatch: ["live-image-inventory.spec.ts", "live-user-browser-gate.spec.ts"]',
            'name: "webkit-mobile"',
            '...devices["iPhone 13"]',
            "PLATFORM_WEB_HERMETIC_BUILD_DIR",
            "image-inventory-results",
        ):
            if required not in image_inventory_config:
                issues.append(
                    "image inventory config must run only the isolated WebKit fixture"
                )
                break
        if "webServer" in image_inventory_config:
            issues.append("image inventory fixture must not start a web or API server")

    try:
        image_inventory_spec = WEB_IMAGE_INVENTORY_SPEC.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        issues.append(f"image inventory fixture is unreadable: {exc}")
    else:
        if (
            'page.route("http://image-inventory.test/**"' not in image_inventory_spec
            or "route.fulfill" not in image_inventory_spec
            or "old-sparky.com" in image_inventory_spec
            or "PLAYWRIGHT_LIVE_BASE_URL" in image_inventory_spec
            or "PLATFORM_QA_BROWSER_GATE_DIR" in image_inventory_spec
        ):
            issues.append(
                "image inventory fixture must fulfill only its local synthetic image/API routes"
            )

    try:
        source_contract_config = WEB_SOURCE_CONTRACT_CONFIG.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        issues.append(f"source-contract Playwright config is unreadable: {exc}")
    else:
        if 'testMatch: "frontend-audit-regressions.spec.ts"' not in source_contract_config:
            issues.append("source-contract runner must own frontend-audit-regressions.spec.ts")
        if "webServer" in source_contract_config:
            issues.append("source-contract runner must not boot browser/API servers")

    if not WEB_HERMETIC_RUNNER.is_file():
        issues.append("single-build web hermetic runner is missing")
    else:
        runner_text = WEB_HERMETIC_RUNNER.read_text(encoding="utf-8")
        if 'PLATFORM_API_BASE_URL="http://127.0.0.1:3199/api/v1"' not in runner_text:
            issues.append("web hermetic build must serialize the shared API rewrite destination")
        if "test:source-contract" not in runner_text:
            issues.append("web hermetic runner must execute source-contract assertions once")
        image_test_command = 'run test:image-inventory:webkit'
        runner_lines = runner_text.splitlines()
        image_test_line = next(
            (
                index
                for index, line in enumerate(runner_lines)
                if image_test_command in line
            ),
            -1,
        )
        image_test_block = (
            "\n".join(runner_lines[image_test_line - 2 : image_test_line + 1])
            if image_test_line >= 2
            else ""
        )
        if (
            not image_test_block
            or 'PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers"' not in image_test_block
            or 'PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR"' not in image_test_block
            or not runner_lines[image_test_line].lstrip().startswith('"$TOOLS_DIR/platform_web_npm.sh"')
        ):
            issues.append(
                "web hermetic runner must use the isolated WebKit inventory with its pinned browser root"
            )

    if not CLASSIFIER_TOOL.is_file():
        issues.append("platform_ci_classifier.py is missing")
    else:
        if tuple(CI_GATE_IDS) != FULL_GATE_IDS:
            issues.append("classifier full route must equal the canonical CI gate registry")
        if not DOCS_ONLY_GATE_IDS or not OUT_OF_SCOPE_GATE_IDS:
            issues.append("classifier reduced routes must have explicit gate ownership")

    auto_text = AUTO_DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    production_text = PRODUCTION_WORKFLOW.read_text(encoding="utf-8")
    issues.extend(source_bound_backup_dispatch_issues(auto_text))
    issues.extend(
        _checkout_credential_issues("platform-production-deploy.yml", production_text)
    )
    issues.extend(_production_secret_scope_issues(production_text))
    for workflow_name, workflow_text in (
        ("auto-deploy", auto_text),
        ("production deploy", production_text),
    ):
        for marker in (
            "platform-ci-route-",
            "target_sha",
            "digest",
        ):
            if marker not in workflow_text:
                issues.append(f"{workflow_name} must validate classifier artifact marker: {marker}")
    for marker in ("classifier_run_id", "classifier_run_attempt"):
        if marker not in auto_text or marker not in production_text:
            issues.append(f"exact classifier provenance input is missing: {marker}")
    if "platform_production_classifier_artifact.py" not in production_text:
        issues.append("production deploy must independently invoke the canonical classifier parser")
    if (
        "platform_production_classifier_artifact.py manifest" not in auto_text
        or "--allow-docs-only" not in auto_text
        or "--allow-candidate-packaging" not in auto_text
        or "--emit-manifest-base64" not in auto_text
    ):
        issues.append("auto-deploy must validate the exact classifier ZIP through the shared parser")
    artifact_parser = PLATFORM_ROOT / "tools" / "platform_production_classifier_artifact.py"
    safe_zip_parser = PLATFORM_ROOT / "tools" / "platform_safe_zip.py"
    try:
        artifact_parser_text = artifact_parser.read_text(encoding="utf-8")
        safe_zip_parser_text = safe_zip_parser.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        issues.append("canonical classifier artifact ZIP parser is missing or unreadable")
    else:
        if "extract_single_manifest" not in artifact_parser_text:
            issues.append("canonical classifier parser must extract the single bounded manifest")
        if '"classifier-manifest.json"' not in safe_zip_parser_text:
            issues.append("safe ZIP parser must bind the exact classifier manifest member")
    if (
        'manifest_args=(--target-sha "$TARGET_SHA"' not in production_text
        or 'manifest "$route_dir/artifact.zip" "${manifest_args[@]}"' not in production_text
        or production_text.count(
            'manifest_args+=(--require-reconcile-source)'
        ) != 1
        or production_text.count(
            'manifest_args+=(--require-reconcile-source --allow-docs-only)'
        ) != 1
        or production_text.count('manifest_args+=(--allow-docs-only)') != 1
        or production_text.count(
            'if [[ "$RECONCILE_MODE" == "true" ]]; then'
        ) != 2
        or "RECONCILE_MODE: ${{ inputs.mode == 'baseline-reconcile' && 'true' || 'false' }}"
        not in production_text
        or "BASELINE_RECONCILE_MODE: ${{ inputs.mode == 'baseline-reconcile' && 'true' || 'false' }}"
        not in production_text
        or 'if [[ "$BASELINE_RECONCILE_MODE" == "true" ]]; then' not in production_text
        or "DEPLOY_MODE: deploy" not in production_text
    ):
        issues.append("production deploy must revalidate the exact classifier manifest before writes")

    if not GOVERNANCE_DOC.is_file():
        issues.append("test-suite-governance.md is missing")
    else:
        governance_text = GOVERNANCE_DOC.read_text(encoding="utf-8")
        gate_table = governance_text.split("## Verification layers", 1)[1].split("##", 1)[0]
        documented_ids = {
            match.group(1)
            for line in gate_table.splitlines()
            if (match := GOVERNANCE_TABLE_ID_RE.match(line))
        }
        unknown_documented = sorted(documented_ids - set(GATES_BY_ID))
        missing_documented = sorted(set(GATES_BY_ID) - documented_ids)
        if unknown_documented:
            issues.append(f"governance documents unknown gate IDs: {', '.join(unknown_documented)}")
        if missing_documented:
            issues.append(f"governance omits registry gate IDs: {', '.join(missing_documented)}")

    for path, text in _workflow_texts():
        for marker in ("--p95-budget-ms", "--p99-budget-ms", "p95_budget_ms", "p99_budget_ms"):
            if marker in text:
                issues.append(f"{path.relative_to(REPO_ROOT)} duplicates load budgets: {marker}")

    if any(not GATES_BY_ID[gate_id].deterministic for gate_id in DETERMINISTIC_GATE_IDS):
        issues.append("deterministic registry contains a production-only gate")
    conditional = {
        gate_id for gate_id in DETERMINISTIC_GATE_IDS if GATES_BY_ID[gate_id].conditional
    }
    if set(CI_GATE_IDS) != set(DETERMINISTIC_GATE_IDS) - conditional:
        issues.append(
            "CI gate list must equal deterministic registry gates minus conditional gates"
        )

    try:
        profiles = load_profiles()
    except Exception as exc:  # Keep the contract self-test's failure concise.
        issues.append(f"canonical load profiles are invalid: {exc}")
    else:
        if len(profiles) < 4:
            issues.append("canonical load profile registry must contain the four baseline profiles")

    external_text = EXTERNAL_LOAD_WORKFLOW.read_text(encoding="utf-8")
    if "runs-on: ubuntu-24.04" not in external_text:
        issues.append("external load workflow must pin the GitHub runner to ubuntu-24.04")
    if "runs-on: ubuntu-latest" in external_text:
        issues.append("external load workflow must not use the floating ubuntu-latest runner")
    if "platform_load.py" not in external_text:
        issues.append("external load workflow must dispatch platform_load.py")
    if "Probe mandatory load PID-namespace containment" not in external_text:
        issues.append("external load workflow must run the mandatory PID-namespace capability probe")
    for marker in (
        "/usr/bin/sudo",
        "/usr/bin/setpriv",
        "/usr/bin/unshare",
        "--pdeathsig",
        "--no-new-privs",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--bounding-set=-all",
        "--pid",
        "--mount-proc",
        "--kill-child=SIGKILL",
        "namespace_closed",
        "namespace-containment-barrier",
        "namespace-containment-manual-barrier",
    ):
        if marker not in external_text:
            issues.append(f"external load workflow is missing containment marker: {marker}")
    for forbidden in (r"--user(?:\s|=|$)", r"--map-root-user(?:\s|=|$)"):
        if re.search(forbidden, external_text):
            issues.append(f"external load workflow must not use unsafe user-namespace flag: {forbidden}")
    canary_workflow = REPO_ROOT / ".github" / "workflows" / "platform-load-containment-canary.yml"
    if not canary_workflow.is_file():
        issues.append("load containment canary workflow is missing")
    else:
        canary_text = canary_workflow.read_text(encoding="utf-8")
        for marker in (
            "runs-on: ubuntu-24.04",
            "probe_pid_namespace_capability",
            "run_supervised",
            "namespace_closed",
            "os.fork()",
            "os.setsid()",
            "nested-descendant",
            "double-fork-grandchild",
            "starttime",
            "heartbeat",
            "descendants_reaped",
            "runtime_supervisor",
            "max_duration_seconds=8.0",
        ):
            if marker not in canary_text:
                issues.append(f"load containment canary is missing marker: {marker}")
        for forbidden in ("secrets.", "platform_load.py run", "manifest", "fixture"):
            if forbidden in canary_text:
                issues.append(f"load containment canary must not contain production marker: {forbidden}")
    load_client_block = _workflow_job_block(external_text, "load-client")
    load_timeout = re.search(r"^    timeout-minutes:\s*(\d+)\s*$", load_client_block, re.MULTILINE)
    if load_timeout is None:
        issues.append("external load-client job must declare an explicit timeout-minutes margin")
    elif "profiles" in locals():
        max_runner_minutes = max(
            int(profile["portfolio"]["cost_budget"]["max_runner_minutes"])
            for profile in profiles.values()
            if profile.get("portfolio", {}).get("status") == "active"
            and profile.get("portfolio", {}).get("class") in {"default", "diagnostic"}
        )
        if int(load_timeout.group(1)) < max_runner_minutes + 30:
            issues.append(
                "external load-client timeout must leave at least 30 minutes after the largest worker budget"
            )
    profile_options_match = re.search(
        r"profile_id:\n(?P<options>.*?)(?:\n\npermissions:)",
        external_text,
        re.DOTALL,
    )
    profile_options = (
        set(re.findall(r"^\s+-\s+([a-z0-9-]+-v[0-9]+)\s*$", profile_options_match.group("options"), re.MULTILINE))
        if profile_options_match
        else set()
    )
    external_profile_ids = {
        profile_id
        for profile_id, profile in (profiles.items() if "profiles" in locals() else [])
        if (
            profile.get("execution", {}).get("generator") == "GitHub-hosted external runner"
            and profile.get("portfolio", {}).get("status") == "active"
            and profile.get("portfolio", {}).get("class") in {"default", "diagnostic"}
        )
    }
    if "profiles" in locals() and profile_options != external_profile_ids:
        issues.append("external load workflow profile choices drift from canonical profiles")
    supervisor = (PLATFORM_ROOT / "tools" / "platform_production_external_fixture_qa.sh").read_text(encoding="utf-8")
    if "measured HTTP generator runs on the" not in supervisor:
        issues.append("origin fixture supervisor must document that measurement stays external")
    if "platform_external_load.py" in supervisor:
        issues.append("origin fixture supervisor must not execute the HTTP generator")
    return issues


def main() -> int:
    issues = collect_issues()
    if issues:
        for issue in issues:
            print(issue)
        return 1
    print("platform verification contract: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
