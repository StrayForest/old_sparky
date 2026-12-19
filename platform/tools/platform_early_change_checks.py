#!/usr/bin/env python3
"""Run one full canonical owner contour with verified owners first.

This changes execution order only. The canonical contour still runs every
catalog-owned ID exactly once, and any uncertainty selects its ordinary order.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Mapping, Sequence


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
if str(PLATFORM_ROOT) not in sys.path:
    sys.path.insert(0, str(PLATFORM_ROOT))
MAX_MANIFEST_BYTES = 1024 * 1024
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
POSITIVE_INTEGER_RE = re.compile(r"[1-9][0-9]{0,31}\Z")

# These entries connect exact production inputs to their already registered
# owner tests. New entries require a corresponding owner-contract assertion.
SOURCE_OWNER_MODULES: Mapping[str, Mapping[str, tuple[str, ...]]] = {
    ".github/workflows/platform-security.yml": {
        "backend-tool-contract": (
            "test_platform_backend_test_catalog",
            "test_platform_release_build_contract",
        ),
        "verification-contract": (
            "test_platform_ci_classifier",
            "test_platform_verification_contract",
        ),
    },
    ".github/workflows/platform-production-external-load.yml": {
        "backend-tool-contract": (
            "test_platform_external_load_workflow_contract",
            "test_platform_maintenance_qa_evidence",
        ),
    },
    "platform/tools/platform_backup_success_guard.py": {
        "backend-tool-contract": ("test_platform_backup_success_guard",),
    },
    "platform/tools/platform_autodeploy_deployment_guard.py": {
        "backend-tool-contract": ("test_platform_backup_probe_workflow_contract",),
    },
    "platform/tools/platform_candidate_acceptance_handoff.py": {
        "backend-tool-contract": (
            "test_platform_candidate_acceptance_parallel_contract",
        ),
    },
    "platform/tools/platform_incident_deploy_baseline.py": {
        "backend-tool-contract": ("test_platform_incident_deploy_baseline",),
    },
    "platform/tools/platform_early_change_checks.py": {
        "backend-tool-contract": ("test_platform_backend_test_catalog",),
        "verification-contract": ("test_platform_verification_contract",),
    },
    "platform/tools/platform_ci_classifier.py": {
        "verification-contract": ("test_platform_ci_classifier",),
    },
    "platform/tools/platform_production_classifier_artifact.py": {
        "verification-contract": ("test_platform_ci_classifier",),
    },
    "platform/tools/platform_release_chain_timing.py": {
        "backend-tool-contract": ("test_platform_release_chain_timing",),
    },
    "platform/tools/platform_release_reuse.py": {
        "backend-tool-contract": ("test_platform_release_build_contract",),
    },
    "platform/tools/platform_test_catalog.py": {
        "backend-tool-contract": ("test_platform_backend_test_catalog",),
        "verification-contract": ("test_platform_verification_contract",),
    },
    "platform/tools/platform_test_runner.py": {
        "backend-tool-contract": ("test_platform_backend_test_catalog",),
        "verification-contract": ("test_platform_verification_contract",),
    },
    "platform/tools/platform_workflow_provenance.py": {
        "backend-tool-contract": ("test_platform_workflow_provenance",),
    },
    "platform/tools/platform_verify.py": {
        "backend-tool-contract": ("test_platform_backend_test_catalog",),
        "verification-contract": ("test_platform_verification_contract",),
    },
}


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _read_manifest(path: Path) -> dict[str, object]:
    try:
        before = os.lstat(path)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_size > MAX_MANIFEST_BYTES
            or before.st_nlink != 1
        ):
            raise ValueError("manifest is not a bounded regular file")
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_nlink != 1
                or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
                or opened.st_size > MAX_MANIFEST_BYTES
            ):
                raise ValueError("manifest changed while opening")
            chunks: list[bytes] = []
            remaining = MAX_MANIFEST_BYTES + 1
            while remaining:
                chunk = os.read(descriptor, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > MAX_MANIFEST_BYTES:
                raise ValueError("manifest exceeds its size bound")
        finally:
            os.close(descriptor)
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError("manifest cannot be read") from exc
    if not isinstance(payload, dict):
        raise ValueError("manifest must be an object")
    return payload


def _event_range(event: str, payload: Mapping[str, object]) -> tuple[str, str]:
    if event == "push":
        base = payload.get("before")
        head = payload.get("after")
        if not head and isinstance(payload.get("head_commit"), Mapping):
            head = payload["head_commit"].get("id")  # type: ignore[index]
    elif event == "pull_request":
        pull = payload.get("pull_request")
        if not isinstance(pull, Mapping):
            raise ValueError("pull request range is missing")
        base_row = pull.get("base")
        head_row = pull.get("head")
        base = base_row.get("sha") if isinstance(base_row, Mapping) else None
        head = head_row.get("sha") if isinstance(head_row, Mapping) else None
    else:
        raise ValueError("event has no selectable change range")
    if (
        not isinstance(base, str)
        or not isinstance(head, str)
        or SHA_RE.fullmatch(base) is None
        or SHA_RE.fullmatch(head) is None
        or set(base) == {"0"}
    ):
        raise ValueError("event change range is malformed")
    return base, head


def _nul_fields(data: bytes) -> list[str]:
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise ValueError("git path output is incomplete")
    try:
        fields = data[:-1].decode("utf-8", errors="strict").split("\0")
    except UnicodeError as exc:
        raise ValueError("git path output is not UTF-8") from exc
    if any(not field for field in fields):
        raise ValueError("git path output contains an empty path")
    return fields


def _parse_name_status(data: bytes) -> tuple[tuple[str, tuple[str, ...]], ...]:
    fields = _nul_fields(data)
    records: list[tuple[str, tuple[str, ...]]] = []
    index = 0
    while index < len(fields):
        status = fields[index]
        index += 1
        path_count = 2 if status.startswith(("R", "C")) else 1
        paths = tuple(fields[index : index + path_count])
        if len(paths) != path_count:
            raise ValueError("git status record is incomplete")
        index += path_count
        if not status or not all(path for path in paths):
            raise ValueError("git status record is malformed")
        records.append((status, paths))
    return tuple(records)


def _git_environment() -> dict[str, str]:
    """Use repository-local Git data without inherited config or diff helpers."""

    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    return environment


def _changed_paths(
    repo_root: Path,
    event: str,
    event_payload: Mapping[str, object],
    expected_target_sha: str,
) -> tuple[tuple[str, ...], tuple[tuple[str, tuple[str, ...]], ...]]:
    base, head = _event_range(event, event_payload)
    if event == "push" and head != expected_target_sha:
        raise ValueError("push head does not match the tested source")
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        env=_git_environment(),
        check=True,
        capture_output=True,
        text=True,
    )
    if completed.stdout.strip() != expected_target_sha:
        raise ValueError("checkout does not match the tested source")
    route_result = subprocess.run(
        [
            "git",
            "--no-pager",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            "-z",
            base,
            head,
            "--",
        ],
        cwd=repo_root,
        env=_git_environment(),
        check=True,
        capture_output=True,
    )
    route_paths = tuple(sorted(set(_nul_fields(route_result.stdout))))
    status_result = subprocess.run(
        [
            "git",
            "--no-pager",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-status",
            "-z",
            "--find-renames",
            base,
            head,
            "--",
        ],
        cwd=repo_root,
        env=_git_environment(),
        check=True,
        capture_output=True,
    )
    records = _parse_name_status(status_result.stdout)
    flattened = tuple(sorted({path for _, paths in records for path in paths}))
    if flattened != tuple(sorted(set(route_paths))):
        # Rename behavior can differ between git's name-only and name-status
        # projections; ambiguous inputs use the full contour order.
        raise ValueError("git path projections disagree")
    return route_paths, records


def _owner_modules(
    paths: Sequence[str],
    records: Sequence[tuple[str, tuple[str, ...]]],
    repo_root: Path,
    contour: str,
) -> tuple[str, ...]:
    if not paths or len(paths) > 64:
        raise ValueError("changed-path count is outside the selector bound")
    if len(records) != len(paths) or any(status != "M" for status, _ in records):
        raise ValueError("added, deleted, renamed or special paths require full order")
    recorded_paths = tuple(sorted(path for _, record_paths in records for path in record_paths))
    if recorded_paths != tuple(sorted(paths)):
        raise ValueError("name-status paths do not match the route manifest")
    module_names: set[str] = set()
    for path in paths:
        if (
            not path
            or path != path.strip()
            or "\\" in path
            or any(ord(character) < 32 or ord(character) == 127 for character in path)
            or path.startswith("/")
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise ValueError("changed path is malformed")
        path_info = repo_root / path
        if path_info.is_symlink() or not path_info.is_file():
            raise ValueError("changed path is absent from the tested source")
        owner_map = SOURCE_OWNER_MODULES.get(path, {})
        modules = owner_map.get(contour)
        if modules is None and path.startswith("platform/docs/"):
            modules = (
                ("test_platform_verification_contract",)
                if contour == "verification-contract"
                else None
            )
        if modules is None and path.startswith("platform/tests/test_") and path.endswith(".py"):
            modules = (Path(path).stem,)
        if not modules:
            raise ValueError("changed path has no exact early owner mapping")
        module_names.update(modules)
    return tuple(sorted(module_names))


def select_priority_modules(
    *,
    contour: str,
    manifest: Mapping[str, object],
    event: str,
    expected_target_sha: str,
    changed_paths: Sequence[str],
    change_records: Sequence[tuple[str, tuple[str, ...]]],
    repo_root: Path,
) -> tuple[tuple[str, ...], str]:
    """Return exact owner modules or a fixed conservative fallback code."""

    try:
        if manifest.get("event") != event or manifest.get("target_sha") != expected_target_sha:
            return (), "source_binding_mismatch"
        if manifest.get("fallback") is not False:
            return (), "classifier_fallback"
        expected_gates = manifest.get("expected_gates")
        required_gate = (
            "backend" if contour == "backend-tool-contract" else "verification-contract"
        )
        if not isinstance(expected_gates, list) or required_gate not in expected_gates:
            return (), "owner_gate_absent"
        if not isinstance(manifest.get("files"), list) or list(manifest["files"]) != list(changed_paths):
            return (), "manifest_path_mismatch"
        modules = _owner_modules(changed_paths, change_records, repo_root, contour)
        if not modules:
            return (), "owner_mapping_empty"

        try:
            from tools.platform_test_catalog import cases_for_contour, discover_test_cases
            from tools.platform_verify import impact_plan
        except ModuleNotFoundError:  # Direct invocation from tools.
            from platform_test_catalog import cases_for_contour, discover_test_cases  # type: ignore[no-redef]
            from platform_verify import impact_plan  # type: ignore[no-redef]

        plan = impact_plan(changed_paths)
        if (
            plan.get("status") != "routed"
            or plan.get("skip_authority") is not False
            or contour not in plan.get("owner_contours", ())
            or required_gate not in plan.get("required_gates", ())
            or not set(modules).issubset(set(plan.get("owner_modules", ())))
        ):
            return (), "owner_route_ambiguous"
        owner_modules = {
            case.module
            for case in cases_for_contour(contour, discover_test_cases())
        }
        if not set(modules).issubset(owner_modules):
            return (), "owner_contour_mismatch"
        return modules, "prioritized"
    except Exception:
        # Selection is an optimization only. Any unexpected selector issue
        # leaves the required full owner contour intact in canonical order.
        return (), "selector_validation_error"


def _expected_gates(value: str) -> list[str]:
    parsed = json.loads(value)
    if not isinstance(parsed, list) or any(not isinstance(item, str) for item in parsed):
        raise ValueError("classifier gate output is malformed")
    return parsed


def validate_classifier_binding(
    manifest: Mapping[str, object],
    *,
    expected_digest: str,
    expected_target_sha: str,
    expected_event: str,
    expected_class: str,
    expected_fallback: str,
    expected_gates: Sequence[str],
) -> None:
    """Validate the downloaded manifest against exact classifier job outputs."""

    from tools.platform_ci_classifier import manifest_digest, validate_manifest

    validate_manifest(manifest, expected_target_sha=expected_target_sha)
    if (
        DIGEST_RE.fullmatch(expected_digest) is None
        or manifest.get("digest") != expected_digest
        or manifest_digest(manifest) != expected_digest
        or manifest.get("event") != expected_event
        or manifest.get("class") != expected_class
        or manifest.get("fallback") is not (expected_fallback == "true")
        or manifest.get("expected_gates") != list(expected_gates)
    ):
        raise ValueError("classifier evidence does not match the exact job outputs")


def validate_workflow_binding(
    *,
    expected_run_id: str,
    expected_run_attempt: str,
    expected_artifact_id: str,
    expected_target_sha: str,
    expected_event: str,
    environment: Mapping[str, str],
) -> None:
    """Bind the downloaded route artifact to the current exact workflow attempt."""

    if any(
        POSITIVE_INTEGER_RE.fullmatch(value) is None
        for value in (expected_run_id, expected_run_attempt, expected_artifact_id)
    ):
        raise ValueError("run or artifact identity is malformed")
    if (
        SHA_RE.fullmatch(expected_target_sha) is None
        or environment.get("GITHUB_RUN_ID") != expected_run_id
        or environment.get("GITHUB_RUN_ATTEMPT") != expected_run_attempt
        or environment.get("GITHUB_SHA") != expected_target_sha
        or environment.get("GITHUB_EVENT_NAME") != expected_event
    ):
        raise ValueError("workflow identity does not match its exact inputs")


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--contour",
        choices=("backend-tool-contract", "verification-contract"),
        required=True,
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--event-payload", type=Path, required=True)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--expected-digest", required=True)
    parser.add_argument("--expected-target-sha", required=True)
    parser.add_argument("--expected-event", required=True)
    parser.add_argument("--expected-class", required=True)
    parser.add_argument("--expected-fallback", choices=("true", "false"), required=True)
    parser.add_argument("--expected-gates", required=True)
    parser.add_argument("--expected-run-id", required=True)
    parser.add_argument("--expected-run-attempt", required=True)
    parser.add_argument("--expected-artifact-id", required=True)
    parser.add_argument("--manifest-output", type=Path, required=True)
    parser.add_argument("--summary-output", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    manifest: dict[str, object] = {}
    paths: tuple[str, ...] = ()
    records: tuple[tuple[str, tuple[str, ...]], ...] = ()
    fallback = "input_validation_error"
    try:
        manifest = _read_manifest(args.manifest)
        validate_classifier_binding(
            manifest,
            expected_digest=args.expected_digest,
            expected_target_sha=args.expected_target_sha,
            expected_event=args.expected_event,
            expected_class=args.expected_class,
            expected_fallback=args.expected_fallback,
            expected_gates=_expected_gates(args.expected_gates),
        )
        validate_workflow_binding(
            expected_run_id=args.expected_run_id,
            expected_run_attempt=args.expected_run_attempt,
            expected_artifact_id=args.expected_artifact_id,
            expected_target_sha=args.expected_target_sha,
            expected_event=args.expected_event,
            environment=os.environ,
        )
        event_payload = _read_manifest(args.event_payload)
        paths, records = _changed_paths(
            args.repo_root.resolve(),
            args.expected_event,
            event_payload,
            args.expected_target_sha,
        )
        modules, fallback = select_priority_modules(
            contour=args.contour,
            manifest=manifest,
            event=args.expected_event,
            expected_target_sha=args.expected_target_sha,
            changed_paths=paths,
            change_records=records,
            repo_root=args.repo_root.resolve(),
        )
    except Exception:
        modules = ()
        fallback = "input_validation_error"

    # Resolve the canonical verifier command once. The helper is deliberately
    # not a second test runner: it invokes the complete required contour.
    command = [
        sys.executable,
        str(PLATFORM_ROOT / "tools/platform_verify.py"),
        args.contour,
    ]
    if modules:
        command.extend(["--prioritize", *modules])
    command.extend(
        [
            "--manifest",
            str(args.manifest_output),
            "--summary",
            str(args.summary_output),
            "--quiet",
        ]
    )
    print(
        "[EARLY OWNER ORDER] "
        + (
            f"contour={args.contour} mode=prioritized module_count={len(modules)}"
            if modules
            else f"contour={args.contour} mode=full reason={fallback}"
        ),
        flush=True,
    )
    try:
        completed = subprocess.run(command, cwd=PLATFORM_ROOT, check=False)
    except OSError:
        print("[EARLY OWNER ORDER] status=runner_unavailable", file=sys.stderr, flush=True)
        return 127
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
