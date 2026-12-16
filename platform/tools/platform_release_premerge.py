#!/usr/bin/env python3
"""Read-only pre-merge release check with an explicit, guarded merge mode.

This program is installed from reviewed source in the root-owned Git common
directory. GitHub responses and artifacts are data only. The pull request
checkout is never imported, compiled, or executed.
"""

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
import tempfile
from types import ModuleType
from typing import Any, Callable, Mapping


REPOSITORY = "StrayForest/old_sparky"
OWNER = "StrayForest"
DEFAULT_BRANCH = "dev"
SECURITY_WORKFLOW_ID = 339062797
SECURITY_WORKFLOW_NAME = "Platform security and build"
SECURITY_WORKFLOW_PATH = ".github/workflows/platform-security.yml"
CODEX_WORKFLOW_NAME = "Platform Codex archive retention companion build"
CODEX_WORKFLOW_PATH = ".github/workflows/platform-codex-archive-retention-build.yml"
SECURITY_CONTEXT = "platform-security-build"
COMMON_ROOT = Path("/root/old_sparky/.git/oldsparky-release-prepush")
MANIFEST_NAME = "manifest.json"
TRUSTED_TOOLS_RELATIVE = Path("trusted/platform/tools")
REF_PATH = "repos/StrayForest/old_sparky/git/ref/heads/dev"
REF_LIMIT = 64 * 1024
PR_LIMIT = 512 * 1024
JSON_LIMIT = 2 * 1024 * 1024
JOB_PAGE_LIMIT = 2 * 1024 * 1024
ARTIFACT_METADATA_LIMIT = 512 * 1024
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_PAGES = 100
PAGE_SIZE = 100
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
DECIMAL_RE = re.compile(r"[1-9][0-9]{0,31}\Z")
PR_RE = re.compile(r"[1-9][0-9]{0,8}\Z")

MANIFEST_FILES = {
    "platform_release_test_pre_push_guard.py": 0o444,
    "platform_release_test_pre_push_hook.py": 0o444,
    "platform_release_premerge.py": 0o444,
    "platform_release_premerge_compatibility.py": 0o444,
    "pre-push": 0o755,
    "trusted/platform/tools/platform_host_tools_candidate.py": 0o444,
    "trusted/platform/tools/platform_host_tools_bundle.py": 0o444,
    "trusted/platform/tools/platform_ci_classifier.py": 0o444,
    "trusted/platform/tools/platform_workflow_provenance.py": 0o444,
    "trusted/platform/tools/platform_task_scratch.py": 0o444,
}


class PremergeError(ValueError):
    """A closed, value-free pre-merge refusal."""


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _decode_json(raw: bytes, *, maximum: int, want_list: bool = False) -> Any:
    if not isinstance(raw, bytes) or not raw or len(raw) > maximum:
        raise PremergeError("api_response_size_invalid")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise PremergeError("api_response_json_invalid") from exc
    if want_list and not isinstance(value, list):
        raise PremergeError("api_response_shape_invalid")
    if not want_list and not isinstance(value, dict):
        raise PremergeError("api_response_shape_invalid")
    return value


def _positive_id(value: object, label: str) -> str:
    if type(value) is int and value > 0:
        value = str(value)
    if not isinstance(value, str) or DECIMAL_RE.fullmatch(value) is None:
        raise PremergeError(f"{label}_invalid")
    return value


def _sha(value: object, label: str) -> str:
    if not isinstance(value, str) or SHA_RE.fullmatch(value) is None:
        raise PremergeError(f"{label}_invalid")
    return value


def _private_write(path: Path, payload: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(path, flags, 0o600)
    try:
        view = memoryview(payload)
        while view:
            count = os.write(descriptor, view)
            if count <= 0:
                raise PremergeError("private_evidence_write_failed")
            view = view[count:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read_regular(path: Path, *, maximum: int, owner: int, group: int) -> bytes:
    descriptor = -1
    try:
        before = path.lstat()
        if (
            not stat.S_ISREG(before.st_mode)
            or stat.S_ISLNK(before.st_mode)
            or before.st_uid != owner
            or before.st_gid != group
            or before.st_nlink != 1
            or before.st_size < 0
            or before.st_size > maximum
            or stat.S_IMODE(before.st_mode) & 0o022
        ):
            raise PremergeError("trusted_file_metadata_invalid")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise PremergeError("trusted_file_changed")
        chunks = bytearray()
        while len(chunks) <= maximum:
            block = os.read(descriptor, min(65536, maximum + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
        after = os.fstat(descriptor)
        after_path = path.lstat()
        if (
            len(chunks) != opened.st_size
            or len(chunks) > maximum
            or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
            or (after_path.st_dev, after_path.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise PremergeError("trusted_file_changed")
        return bytes(chunks)
    except PremergeError:
        raise
    except OSError as exc:
        raise PremergeError("trusted_file_unavailable") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def verify_install_manifest(
    common_root: Path,
    *,
    owner: int,
    group: int,
) -> dict[str, Any]:
    """Verify the complete immutable common-dir payload before GH auth use."""
    try:
        root_meta = common_root.lstat()
        if (
            not stat.S_ISDIR(root_meta.st_mode)
            or stat.S_ISLNK(root_meta.st_mode)
            or root_meta.st_uid != owner
            or root_meta.st_gid != group
            or stat.S_IMODE(root_meta.st_mode) != 0o700
        ):
            raise PremergeError("trusted_install_root_invalid")
        for relative, expected_mode in (
            (Path("trusted"), 0o555),
            (Path("trusted/platform"), 0o555),
            (TRUSTED_TOOLS_RELATIVE, 0o555),
        ):
            directory = common_root / relative
            metadata = directory.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or stat.S_ISLNK(metadata.st_mode)
                or metadata.st_uid != owner
                or metadata.st_gid != group
                or stat.S_IMODE(metadata.st_mode) != expected_mode
            ):
                raise PremergeError("trusted_install_directory_invalid")
        manifest_path = common_root / MANIFEST_NAME
        manifest_meta = manifest_path.lstat()
        if (
            not stat.S_ISREG(manifest_meta.st_mode)
            or stat.S_ISLNK(manifest_meta.st_mode)
            or manifest_meta.st_uid != owner
            or manifest_meta.st_gid != group
            or manifest_meta.st_nlink != 1
            or stat.S_IMODE(manifest_meta.st_mode) != 0o600
        ):
            raise PremergeError("trusted_manifest_metadata_invalid")
        manifest_raw = _read_regular(manifest_path, maximum=64 * 1024, owner=owner, group=group)
        manifest = json.loads(manifest_raw.decode("ascii"), object_pairs_hook=_strict_object)
        canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
        if manifest_raw != canonical or not isinstance(manifest, dict) or set(manifest) != {"schema", "source_sha", "files"}:
            raise PremergeError("trusted_manifest_schema_invalid")
        if type(manifest.get("schema")) is not int or manifest["schema"] != 1:
            raise PremergeError("trusted_manifest_schema_invalid")
        if not isinstance(manifest.get("source_sha"), str) or SHA_RE.fullmatch(manifest["source_sha"]) is None:
            raise PremergeError("trusted_manifest_source_invalid")
        files = manifest.get("files")
        if not isinstance(files, dict) or set(files) != set(MANIFEST_FILES):
            raise PremergeError("trusted_manifest_inventory_invalid")
        common_dir: Path | None = None
        hooks_dir: Path | None = None
        for relative, expected_mode in MANIFEST_FILES.items():
            record = files.get(relative)
            if (
                not isinstance(record, dict)
                or set(record) != {"sha256", "mode"}
                or not isinstance(record.get("sha256"), str)
                or SHA256_RE.fullmatch(record["sha256"]) is None
                or type(record.get("mode")) is not int
                or record["mode"] != expected_mode
            ):
                raise PremergeError("trusted_manifest_record_invalid")
            if relative == "pre-push":
                common_dir = common_root.parent
                hooks_dir = common_dir / "hooks"
                for directory, expected_directory_mode in (
                    (common_dir, 0o755),
                    (hooks_dir, 0o755),
                ):
                    directory_meta = directory.lstat()
                    if (
                        not stat.S_ISDIR(directory_meta.st_mode)
                        or stat.S_ISLNK(directory_meta.st_mode)
                        or directory_meta.st_uid != owner
                        or directory_meta.st_gid != group
                        or stat.S_IMODE(directory_meta.st_mode) != expected_directory_mode
                    ):
                        raise PremergeError("trusted_hook_directory_invalid")
                path = hooks_dir / "pre-push"
            else:
                path = common_root / relative
            data = _read_regular(path, maximum=2 * 1024 * 1024, owner=owner, group=group)
            metadata = path.lstat()
            if stat.S_IMODE(metadata.st_mode) != expected_mode:
                raise PremergeError("trusted_payload_mode_invalid")
            if hashlib.sha256(data).hexdigest() != record["sha256"]:
                raise PremergeError("trusted_payload_digest_invalid")
        if common_dir is None or hooks_dir is None:
            raise PremergeError("trusted_hook_directory_invalid")
        if (common_root / TRUSTED_TOOLS_RELATIVE / "__pycache__").exists():
            raise PremergeError("trusted_bytecode_cache_present")
        return manifest
    except PremergeError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise PremergeError("trusted_manifest_invalid") from exc


def _validate_api_path(path: str) -> tuple[int, bool]:
    """Return the output bound and JSON/binary kind for one fixed API route."""
    patterns = (
        (re.escape(REF_PATH), REF_LIMIT, False),
        (r"repos/StrayForest/old_sparky/pulls/[1-9][0-9]{0,8}", PR_LIMIT, False),
        (r"repos/StrayForest/old_sparky/actions/workflows/339062797/runs\?event=pull_request&head_sha=[0-9a-f]{40}&per_page=100&page=[1-9][0-9]{0,2}", JSON_LIMIT, False),
        (r"repos/StrayForest/old_sparky/actions/runs/[1-9][0-9]{0,31}", JSON_LIMIT, False),
        (r"repos/StrayForest/old_sparky/actions/runs/[1-9][0-9]{0,31}/attempts/[1-9][0-9]{0,31}", JSON_LIMIT, False),
        (r"repos/StrayForest/old_sparky/actions/runs/[1-9][0-9]{0,31}/attempts/[1-9][0-9]{0,31}/jobs\?per_page=100&page=[1-9][0-9]{0,2}", JOB_PAGE_LIMIT, False),
        (r"repos/StrayForest/old_sparky/actions/runs/[1-9][0-9]{0,31}/artifacts\?name=platform-ci-(?:summary|route)-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}&per_page=100", JSON_LIMIT, False),
        (r"repos/StrayForest/old_sparky/actions/artifacts/[1-9][0-9]{0,31}", ARTIFACT_METADATA_LIMIT, False),
        (r"repos/StrayForest/old_sparky/actions/artifacts/[1-9][0-9]{0,31}/zip", MAX_ARTIFACT_BYTES, True),
        (r"repos/StrayForest/old_sparky/git/matching-refs/pull/[1-9][0-9]{0,8}/merge", JSON_LIMIT, False),
        (r"repos/StrayForest/old_sparky/commits/[0-9a-f]{40}", JSON_LIMIT, False),
        (r"repos/StrayForest/old_sparky/commits/[0-9a-f]{40}/statuses\?per_page=100&page=[1-9][0-9]{0,2}", JOB_PAGE_LIMIT, False),
        (r"repos/StrayForest/old_sparky/actions/runs\?event=pull_request&head_sha=[0-9a-f]{40}&per_page=100&page=[1-9][0-9]{0,2}", JSON_LIMIT, False),
    )
    for pattern, maximum, binary in patterns:
        if re.fullmatch(pattern, path):
            return maximum, binary
    raise PremergeError("github_api_path_invalid")


def _trusted_compatibility_module(common_root: Path) -> ModuleType:
    path = common_root / "platform_release_premerge_compatibility.py"
    source = _read_regular(path, maximum=512 * 1024, owner=0, group=0)
    module = ModuleType("_trusted_release_premerge_compatibility")
    module.__file__ = str(path)
    try:
        exec(compile(source, str(path), "exec", dont_inherit=True), module.__dict__)
    except Exception as exc:
        raise PremergeError("trusted_probe_load_failed") from exc
    return module


def _load_trusted_candidate(common_root: Path) -> tuple[ModuleType, ModuleType]:
    tools = common_root / TRUSTED_TOOLS_RELATIVE
    candidate_path = tools / "platform_host_tools_candidate.py"
    source = _read_regular(candidate_path, maximum=2 * 1024 * 1024, owner=0, group=0)
    module_name = "_trusted_release_host_tools_candidate"
    module = ModuleType(module_name)
    module.__file__ = str(candidate_path)
    module.__package__ = ""
    sys.modules[module_name] = module
    try:
        exec(compile(source, str(candidate_path), "exec", dont_inherit=True), module.__dict__)
        provenance = sys.modules["_oldsparky_trusted_platform_tools.platform_workflow_provenance"]
    except Exception as exc:
        sys.modules.pop(module_name, None)
        raise PremergeError("trusted_security_validator_load_failed") from exc
    if not isinstance(provenance, ModuleType):
        raise PremergeError("trusted_security_validator_load_failed")
    return module, provenance


def _gh_auth(compatibility: ModuleType) -> None:
    gh = compatibility._validate_gh_cli()
    try:
        result = subprocess.run(
            [str(gh), "auth", "status", "--hostname", "github.com"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PremergeError("github_authentication_unavailable") from exc
    if result.returncode != 0:
        raise PremergeError("github_authentication_unavailable")


def _github_get_factory(compatibility: ModuleType) -> Callable[[str, int | None], bytes]:
    def get(path: str, maximum: int | None = None) -> bytes:
        expected, binary = _validate_api_path(path)
        if maximum is not None and (type(maximum) is not int or maximum <= 0 or maximum > expected):
            raise PremergeError("api_response_limit_invalid")
        args = [
            "api", "--hostname", "github.com", "--method", "GET",
            "--header", "Accept: application/vnd.github+json",
            "--header", "X-GitHub-Api-Version: 2022-11-28",
            "--header", "Cache-Control: no-cache", path,
        ]
        try:
            return compatibility._run_bounded_gh(args, limit=maximum or expected)
        except compatibility.CompatibilityError as exc:
            raise PremergeError("github_api_request_failed") from exc
    return get


def _github_put_factory(compatibility: ModuleType) -> Callable[[int, str], bytes]:
    def merge(pull_request: int, expected_head_sha: str) -> bytes:
        if type(pull_request) is not int or pull_request <= 0 or SHA_RE.fullmatch(expected_head_sha) is None:
            raise PremergeError("merge_request_binding_invalid")
        path = f"repos/{REPOSITORY}/pulls/{pull_request}/merge"
        args = [
            "api", "--hostname", "github.com", "--method", "PUT",
            "--header", "Accept: application/vnd.github+json",
            "--header", "X-GitHub-Api-Version: 2022-11-28",
            "--header", "Cache-Control: no-cache",
            path,
            "--field", f"sha={expected_head_sha}",
            "--field", "merge_method=merge",
        ]
        try:
            return compatibility._run_bounded_gh(args, limit=16 * 1024)
        except (OSError, subprocess.SubprocessError, compatibility.CompatibilityError) as exc:
            raise PremergeError("merge_api_request_failed_ambiguous") from exc
    return merge


def _get_json(github_get: Callable[..., bytes], path: str, *, maximum: int | None = None) -> Any:
    bound, binary = _validate_api_path(path)
    if binary:
        raise PremergeError("json_endpoint_expected")
    return _decode_json(github_get(path, maximum), maximum=maximum or bound)


def _collect_pages(
    provenance: ModuleType,
    github_get: Callable[..., bytes],
    path_for_page: Callable[[int], str],
    *,
    collection_key: str,
    rows_limit: int = 10_000,
) -> list[Mapping[str, Any]]:
    def fetch(page_number: int) -> object:
        path = path_for_page(page_number)
        bound, binary = _validate_api_path(path)
        if binary:
            raise PremergeError("json_endpoint_expected")
        raw = github_get(path, bound)
        is_status_list = "/statuses?per_page=" in path
        return _decode_json(raw, maximum=bound, want_list=is_status_list)
    try:
        return provenance.collect_github_api_pages(
            fetch,
            collection_key=collection_key,
            rows_limit=rows_limit,
            page_limit=MAX_PAGES,
            page_size=PAGE_SIZE,
        )
    except Exception as exc:
        raise PremergeError("github_api_pages_invalid") from exc


def _pr_identity(pr: Mapping[str, Any], *, number: int, candidate_sha: str) -> tuple[str, str, str, str]:
    try:
        base = pr["base"]
        head = pr["head"]
        if (
            type(pr.get("number")) is not int
            or pr["number"] != number
            or pr.get("state") != "open"
            or pr.get("draft") is not False
            or not isinstance(base, dict)
            or not isinstance(head, dict)
            or base.get("ref") != DEFAULT_BRANCH
            or not isinstance(base.get("repo"), dict)
            or base["repo"].get("full_name") != REPOSITORY
            or not isinstance(base.get("sha"), str)
            or not isinstance(head.get("repo"), dict)
            or head["repo"].get("full_name") != REPOSITORY
            or not isinstance(head.get("ref"), str)
            or not isinstance(head.get("sha"), str)
            or head.get("sha") != candidate_sha
            or not isinstance(pr.get("merge_commit_sha"), str)
        ):
            raise PremergeError("pull_request_source_binding_invalid")
        base_sha = _sha(base["sha"], "pull_request_base_sha")
        head_sha = _sha(head["sha"], "pull_request_head_sha")
        merge_sha = _sha(pr["merge_commit_sha"], "pull_request_merge_sha")
        head_ref = head["ref"]
        if not head_ref or len(head_ref) > 200 or head_ref.startswith("/") or ".." in head_ref:
            raise PremergeError("pull_request_head_ref_invalid")
        if merge_sha == head_sha or base_sha == head_sha:
            raise PremergeError("pull_request_merge_identity_invalid")
        return base_sha, head_sha, head_ref, merge_sha
    except (KeyError, TypeError) as exc:
        raise PremergeError("pull_request_shape_invalid") from exc


def _matching_run_rows(
    rows: list[Mapping[str, Any]],
    *,
    number: int,
    base_sha: str,
    candidate_sha: str,
    head_ref: str,
    workflow_name: str,
    workflow_path: str,
    workflow_id: int | None,
) -> list[Mapping[str, Any]]:
    matches: list[Mapping[str, Any]] = []
    for row in rows:
        if workflow_id is None and (row.get("path") != workflow_path or row.get("name") != workflow_name):
            continue
        if workflow_id is not None and (
            row.get("workflow_id") != workflow_id
            or row.get("path") != workflow_path
            or row.get("name") != workflow_name
        ):
            raise PremergeError("security_workflow_identity_invalid")
        if row.get("event") != "pull_request" or row.get("head_sha") != candidate_sha:
            if workflow_id is not None:
                raise PremergeError("security_workflow_run_filter_invalid")
            continue
        repository = row.get("repository")
        head_repository = row.get("head_repository")
        if (
            not isinstance(repository, Mapping)
            or repository.get("full_name") != REPOSITORY
            or not isinstance(head_repository, Mapping)
            or head_repository.get("full_name") != REPOSITORY
            or row.get("head_branch") != head_ref
        ):
            raise PremergeError("workflow_run_repository_or_head_invalid")
        pull_requests = row.get("pull_requests")
        if not isinstance(pull_requests, list) or len(pull_requests) != 1:
            raise PremergeError("workflow_run_pull_request_association_invalid")
        association = pull_requests[0]
        if not isinstance(association, Mapping):
            raise PremergeError("workflow_run_pull_request_association_invalid")
        if association.get("number") != number:
            continue
        base = association.get("base")
        head = association.get("head")
        if (
            not isinstance(base, Mapping)
            or not isinstance(head, Mapping)
            or base.get("sha") != base_sha
            or base.get("ref") != DEFAULT_BRANCH
            or head.get("sha") != candidate_sha
            or head.get("ref") != head_ref
        ):
            raise PremergeError("workflow_run_pull_request_snapshot_invalid")
        matches.append(row)
    if len(matches) != 1:
        raise PremergeError("workflow_run_missing_or_ambiguous")
    return matches


def _capture_context(
    candidate: ModuleType,
    provenance: ModuleType,
    github_get: Callable[..., bytes],
    *,
    number: int,
    candidate_sha: str,
    expected_base_sha: str,
    temp_root: Path,
) -> tuple[Any, dict[str, Any], dict[str, Any], dict[str, Any]]:
    pr_raw = github_get(f"repos/{REPOSITORY}/pulls/{number}", PR_LIMIT)
    pr_payload = _decode_json(pr_raw, maximum=PR_LIMIT)
    base_sha, head_sha, head_ref, merge_sha = _pr_identity(
        pr_payload, number=number, candidate_sha=candidate_sha
    )
    if base_sha != expected_base_sha:
        raise PremergeError("pull_request_base_changed")
    rows = _collect_pages(
        provenance,
        github_get,
        lambda page: (
            f"repos/{REPOSITORY}/actions/workflows/{SECURITY_WORKFLOW_ID}/runs"
            f"?event=pull_request&head_sha={candidate_sha}&per_page=100&page={page}"
        ),
        collection_key="workflow_runs",
        rows_limit=5000,
    )
    matches = _matching_run_rows(
        rows,
        number=number,
        base_sha=base_sha,
        candidate_sha=candidate_sha,
        head_ref=head_ref,
        workflow_name=SECURITY_WORKFLOW_NAME,
        workflow_path=SECURITY_WORKFLOW_PATH,
        workflow_id=SECURITY_WORKFLOW_ID,
    )
    listed = matches[0]
    run_id = _positive_id(listed.get("id"), "security_run_id")
    attempt = _positive_id(listed.get("run_attempt"), "security_run_attempt")
    exact_raw = github_get(
        f"repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}", JSON_LIMIT
    )
    latest_raw = github_get(f"repos/{REPOSITORY}/actions/runs/{run_id}", JSON_LIMIT)
    exact = _decode_json(exact_raw, maximum=JSON_LIMIT)
    latest = _decode_json(latest_raw, maximum=JSON_LIMIT)
    merge_ref_raw = github_get(
        f"repos/{REPOSITORY}/git/matching-refs/pull/{number}/merge", JSON_LIMIT
    )
    commit_raw = github_get(f"repos/{REPOSITORY}/commits/{merge_sha}", JSON_LIMIT)
    _decode_json(merge_ref_raw, maximum=JSON_LIMIT, want_list=True)
    _decode_json(commit_raw, maximum=JSON_LIMIT)
    event = {"workflow_run": exact}
    files = {
        "event.json": json.dumps(event, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        "run.json": exact_raw,
        "latest.json": latest_raw,
        "pr.json": pr_raw,
        "merge-ref.json": merge_ref_raw,
        "commit.json": commit_raw,
    }
    paths: dict[str, Path] = {}
    for name, value in files.items():
        path = temp_root / name
        _private_write(path, value)
        paths[name] = path
    context_path = temp_root / "context.json"
    try:
        context = candidate.validate_context(
            paths["event.json"],
            paths["run.json"],
            paths["pr.json"],
            paths["merge-ref.json"],
            paths["commit.json"],
            output=context_path,
            latest_run_path=paths["latest.json"],
        )
    except Exception as exc:
        raise PremergeError("security_context_invalid") from exc
    if (
        context.original_base_sha != base_sha
        or context.original_source_head_sha != candidate_sha
        or context.tested_merge_sha != merge_sha
        or context.original_head_ref != head_ref
    ):
        raise PremergeError("security_context_binding_invalid")
    context_payload = json.loads(context_path.read_text(encoding="ascii"))
    return context, context_payload, exact, latest


def _check_security_status(
    provenance: ModuleType,
    github_get: Callable[..., bytes],
    *,
    context: Any,
    exact_run: Mapping[str, Any],
) -> Mapping[str, Any]:
    statuses = _collect_pages(
        provenance,
        github_get,
        lambda page: (
            f"repos/{REPOSITORY}/commits/{context.tested_merge_sha}/statuses"
            f"?per_page=100&page={page}"
        ),
        collection_key="statuses",
        rows_limit=10_000,
    )
    try:
        marker = provenance.latest_context_status(
            statuses,
            context=SECURITY_CONTEXT,
            now=datetime.now(timezone.utc),
            max_age=provenance.STATUS_MAX_AGE,
            max_future_skew=provenance.STATUS_MAX_FUTURE_SKEW,
        )
        target_url = provenance.canonical_attempt_url(
            exact_run,
            expected_run_id=context.run_id,
            expected_attempt=context.run_attempt,
        )
        provenance.validate_actions_bot_status(
            marker,
            expected_context=SECURITY_CONTEXT,
            expected_state="success",
            expected_target_url=target_url,
            expected_description=provenance.SECURITY_SUCCESS_DESCRIPTION,
        )
    except Exception as exc:
        raise PremergeError("security_status_invalid") from exc
    return marker


def _codex_companion_state(
    provenance: ModuleType,
    github_get: Callable[..., bytes],
    *,
    number: int,
    base_sha: str,
    candidate_sha: str,
    head_ref: str,
) -> str:
    rows = _collect_pages(
        provenance,
        github_get,
        lambda page: (
            f"repos/{REPOSITORY}/actions/runs?event=pull_request&head_sha={candidate_sha}"
            f"&per_page=100&page={page}"
        ),
        collection_key="workflow_runs",
        rows_limit=10_000,
    )
    matching: list[Mapping[str, Any]] = []
    for run in rows:
        if run.get("path") != CODEX_WORKFLOW_PATH and run.get("name") != CODEX_WORKFLOW_NAME:
            continue
        if run.get("path") != CODEX_WORKFLOW_PATH or run.get("name") != CODEX_WORKFLOW_NAME:
            raise PremergeError("codex_companion_workflow_identity_invalid")
        if run.get("event") != "pull_request" or run.get("head_sha") != candidate_sha:
            raise PremergeError("codex_companion_source_invalid")
        repository = run.get("repository")
        head_repository = run.get("head_repository")
        if (
            not isinstance(repository, Mapping)
            or repository.get("full_name") != REPOSITORY
            or not isinstance(head_repository, Mapping)
            or head_repository.get("full_name") != REPOSITORY
            or run.get("head_branch") != head_ref
        ):
            raise PremergeError("codex_companion_repository_invalid")
        pull_requests = run.get("pull_requests")
        if not isinstance(pull_requests, list) or len(pull_requests) != 1 or not isinstance(pull_requests[0], Mapping):
            raise PremergeError("codex_companion_association_invalid")
        association = pull_requests[0]
        if association.get("number") != number:
            continue
        base = association.get("base")
        head = association.get("head")
        if (
            not isinstance(base, Mapping)
            or not isinstance(head, Mapping)
            or base.get("sha") != base_sha
            or base.get("ref") != DEFAULT_BRANCH
            or head.get("sha") != candidate_sha
            or head.get("ref") != head_ref
        ):
            raise PremergeError("codex_companion_association_invalid")
        matching.append(run)
    if not matching:
        return "not_triggered"
    if len(matching) != 1:
        raise PremergeError("codex_companion_run_ambiguous")
    run = matching[0]
    status = run.get("status")
    conclusion = run.get("conclusion")
    if status in {"queued", "pending", "waiting", "requested", "in_progress"} and conclusion is None:
        return "pending_allowed"
    if status == "completed" and conclusion == "success":
        return "completed_success"
    raise PremergeError("codex_companion_failed_or_invalid")


def _artifact_pair(
    candidate: ModuleType,
    github_get: Callable[..., bytes],
    *,
    run_id: str,
    attempt: str,
    candidate_sha: str,
    head_ref: str,
    kind: str,
    temp_root: Path,
) -> tuple[Path, Path, Path]:
    name = f"platform-ci-{kind}-{run_id}-{attempt}"
    listing_path = (
        f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?name={name}&per_page=100"
    )
    listing_raw = github_get(listing_path, JSON_LIMIT)
    listing = _decode_json(listing_raw, maximum=JSON_LIMIT)
    artifacts = listing.get("artifacts")
    if (
        type(listing.get("total_count")) is not int
        or listing["total_count"] != 1
        or not isinstance(artifacts, list)
        or len(artifacts) != 1
        or not isinstance(artifacts[0], Mapping)
    ):
        raise PremergeError("security_artifact_missing_or_ambiguous")
    listed = artifacts[0]
    artifact_id = _positive_id(listed.get("id"), "security_artifact_id")
    if listed.get("name") != name or listed.get("expired") is not False:
        raise PremergeError("security_artifact_list_identity_invalid")
    workflow_run = listed.get("workflow_run")
    if not isinstance(workflow_run, Mapping) or any(
        (
            workflow_run.get("id") != int(run_id),
            "head_sha" in workflow_run and workflow_run.get("head_sha") != candidate_sha,
            "head_branch" in workflow_run and workflow_run.get("head_branch") != head_ref,
            "run_attempt" in workflow_run and workflow_run.get("run_attempt") != int(attempt),
        )
    ):
        raise PremergeError("security_artifact_list_binding_invalid")
    detail_path = f"repos/{REPOSITORY}/actions/artifacts/{artifact_id}"
    detail_raw = github_get(detail_path, ARTIFACT_METADATA_LIMIT)
    detail = _decode_json(detail_raw, maximum=ARTIFACT_METADATA_LIMIT)
    if (
        detail.get("id") != int(artifact_id)
        or detail.get("name") != name
        or detail.get("expired") is not False
        or detail.get("digest") != listed.get("digest")
        or detail.get("size_in_bytes") != listed.get("size_in_bytes")
    ):
        raise PremergeError("security_artifact_detail_binding_invalid")
    detail_workflow = detail.get("workflow_run")
    if not isinstance(detail_workflow, Mapping) or any(
        (
            detail_workflow.get("id") != int(run_id),
            detail_workflow.get("head_sha") != candidate_sha,
            detail_workflow.get("head_branch") != head_ref,
            "run_attempt" in detail_workflow and detail_workflow.get("run_attempt") != int(attempt),
            "head_sha" in workflow_run and detail_workflow.get("head_sha") != workflow_run.get("head_sha"),
            "head_branch" in workflow_run and detail_workflow.get("head_branch") != workflow_run.get("head_branch"),
            "run_attempt" in workflow_run
            and detail_workflow.get("run_attempt") != workflow_run.get("run_attempt"),
        )
    ):
        raise PremergeError("security_artifact_detail_binding_invalid")
    size = detail.get("size_in_bytes")
    if type(size) is not int or not 0 < size <= MAX_ARTIFACT_BYTES:
        raise PremergeError("security_artifact_size_invalid")
    archive_path = f"repos/{REPOSITORY}/actions/artifacts/{artifact_id}/zip"
    archive_raw = github_get(archive_path, size)
    if len(archive_raw) != size:
        raise PremergeError("security_artifact_archive_size_invalid")
    list_file = temp_root / f"{kind}-listing.json"
    detail_file = temp_root / f"{kind}-metadata.json"
    archive_file = temp_root / f"{kind}.zip"
    _private_write(list_file, listing_raw)
    _private_write(detail_file, detail_raw)
    _private_write(archive_file, archive_raw)
    try:
        selected = candidate.select_artifact_id(
            list_file,
            name=name,
            run_id=run_id,
            run_attempt=attempt,
        )
    except Exception as exc:
        raise PremergeError("security_artifact_selection_invalid") from exc
    if selected != artifact_id:
        raise PremergeError("security_artifact_selection_invalid")
    return detail_file, archive_file, list_file


def _verify_security_evidence(
    candidate: ModuleType,
    provenance: ModuleType,
    github_get: Callable[..., bytes],
    *,
    context_path: Path,
    exact_run: Mapping[str, Any],
    number: int,
    candidate_sha: str,
    head_ref: str,
    temp_root: Path,
) -> dict[str, Any]:
    run_id = str(exact_run["id"])
    attempt = str(exact_run["run_attempt"])
    jobs = _collect_pages(
        provenance,
        github_get,
        lambda page: (
            f"repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}/jobs"
            f"?per_page=100&page={page}"
        ),
        collection_key="jobs",
        rows_limit=1000,
    )
    if len(jobs) > PAGE_SIZE:
        raise PremergeError("security_job_set_exceeds_bound")
    jobs_file = temp_root / "jobs.json"
    _private_write(
        jobs_file,
        json.dumps(
            {"total_count": len(jobs), "jobs": jobs},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii"),
    )
    summary_metadata, summary_archive, _summary_listing = _artifact_pair(
        candidate,
        github_get,
        run_id=run_id,
        attempt=attempt,
        candidate_sha=candidate_sha,
        head_ref=head_ref,
        kind="summary",
        temp_root=temp_root,
    )
    route_metadata, route_archive, _route_listing = _artifact_pair(
        candidate,
        github_get,
        run_id=run_id,
        attempt=attempt,
        candidate_sha=candidate_sha,
        head_ref=head_ref,
        kind="route",
        temp_root=temp_root,
    )
    try:
        expected_summary_id = str(json.loads(summary_metadata.read_text(encoding="utf-8"))["id"])
        expected_route_id = str(json.loads(route_metadata.read_text(encoding="utf-8"))["id"])
        summary_result = candidate._read_summary_artifact(
            context_path,
            summary_metadata,
            summary_archive,
            expected_artifact_id=expected_summary_id,
        )
        route_result = candidate._read_route_artifact(
            context_path,
            route_metadata,
            route_archive,
            expected_artifact_id=expected_route_id,
        )
        context = candidate.load_context(context_path)
        if summary_result.pop("context") != context or route_result.pop("context") != context:
            raise PremergeError("security_artifact_context_invalid")
        summary = summary_result.get("summary")
        manifest = route_result.get("manifest")
        if not isinstance(summary, Mapping) or not isinstance(manifest, Mapping):
            raise PremergeError("security_artifact_payload_invalid")
        classifier = candidate.classifier
        classifier.validate_manifest(manifest, expected_target_sha=context.tested_merge_sha)
        canonical_manifest = classifier.classify(
            manifest.get("files", []),
            event="pull_request",
            branch=context.original_head_ref,
            target_sha=context.tested_merge_sha,
            repository_ready=True,
            same_repository_dev_pr=True,
        )
        if canonical_manifest != manifest:
            raise PremergeError("security_route_not_canonical")
        _validate_summary_payload(candidate, summary, manifest, context)
        if manifest.get("class") == "full":
            candidate.verify_jobs(jobs_file, context, summary)
        else:
            candidate._validate_disposition_jobs(
                jobs_file,
                context,
                expected_gates=manifest["expected_gates"],
            )
        result = {
            "context": context.as_payload(),
            "summary": dict(summary),
            "route_class": manifest.get("class"),
            "manifest_digest": manifest.get("digest"),
            "summary_artifact_id": summary_result.get("artifact_id"),
            "route_artifact_id": route_result.get("artifact_id"),
        }
    except Exception as exc:
        if isinstance(exc, PremergeError):
            raise
        raise PremergeError("security_evidence_invalid") from exc
    if (
        not isinstance(result, dict)
        or result.get("summary", {}).get("tested_sha") != result.get("context", {}).get("tested_merge", {}).get("sha")
    ):
        raise PremergeError("security_evidence_binding_invalid")
    return result


def _validate_summary_payload(
    candidate: ModuleType,
    summary: Mapping[str, Any],
    manifest: Mapping[str, Any],
    context: Any,
) -> None:
    """Accept each canonical successful PR route, including web-only PRs."""
    try:
        candidate._validate_summary_provenance(summary, context)
        classifier = candidate.classifier
        expected_gates = manifest.get("expected_gates")
        all_gates = classifier.FULL_GATE_IDS
        gate_results = summary.get("gate_results")
        if (
            manifest.get("event") != "pull_request"
            or manifest.get("target_sha") != context.tested_merge_sha
            or manifest.get("deployable") is not False
            or not isinstance(expected_gates, list)
            or summary.get("schema") != 1
            or summary.get("tested_sha") != context.tested_merge_sha
            or summary.get("event") != "pull_request"
            or summary.get("route_event") != "pull_request"
            or summary.get("class") != manifest.get("class")
            or summary.get("reason") != manifest.get("reason")
            or summary.get("deployable") is not False
            or summary.get("fallback") is not manifest.get("fallback")
            or summary.get("runtime_sensitive") is not manifest.get("runtime_sensitive")
            or summary.get("manifest_digest") != manifest.get("digest")
            or summary.get("expected_gates") != expected_gates
            or not isinstance(gate_results, Mapping)
            or set(gate_results) != set(all_gates)
            or any(
                gate_results[gate] != ("success" if gate in expected_gates else "skipped")
                for gate in all_gates
            )
        ):
            raise PremergeError("security_summary_route_or_gates_invalid")
        runtime_required = manifest.get("runtime_sensitive") is True or manifest.get("fallback") is True
        conditional = summary.get("conditional_gate_results")
        expected_conditional = "success" if runtime_required else "skipped"
        if (
            not isinstance(conditional, Mapping)
            or set(conditional) != {"release-runtime", "release-runtime-real"}
            or summary.get("requires_release_runtime") is not runtime_required
            or summary.get("requires_real_release_runtime") is not runtime_required
            or conditional.get("release-runtime") != expected_conditional
            or conditional.get("release-runtime-real") != expected_conditional
            or summary.get("missing_or_failed") != []
            or summary.get("route_errors") != []
            or summary.get("status_start_result") != "skipped"
            or summary.get("passed") is not True
        ):
            raise PremergeError("security_summary_completion_invalid")
    except PremergeError:
        raise
    except Exception as exc:
        raise PremergeError("security_summary_invalid") from exc


def _capture_current_state(
    candidate: ModuleType,
    provenance: ModuleType,
    parse_dev_ref: Callable[[bytes], str],
    github_get: Callable[..., bytes],
    *,
    number: int,
    candidate_sha: str,
    expected_base_sha: str,
    temp_root: Path,
    verify_artifacts: bool,
) -> tuple[dict[str, Any], Any, dict[str, Any], str, Mapping[str, Any]]:
    try:
        current_dev = parse_dev_ref(github_get(REF_PATH, REF_LIMIT))
    except Exception:
        # The candidate validator is trusted, but its source does not own the
        # production ref contract. The sibling compatibility verifier does.
        raise PremergeError("authoritative_dev_ref_invalid") from None
    if current_dev != expected_base_sha:
        raise PremergeError("authoritative_dev_base_changed")
    context, context_payload, exact, _latest = _capture_context(
        candidate,
        provenance,
        github_get,
        number=number,
        candidate_sha=candidate_sha,
        expected_base_sha=expected_base_sha,
        temp_root=temp_root,
    )
    status = _check_security_status(provenance, github_get, context=context, exact_run=exact)
    if verify_artifacts:
        evidence = _verify_security_evidence(
            candidate,
            provenance,
            github_get,
            context_path=temp_root / "context.json",
            exact_run=exact,
            number=number,
            candidate_sha=candidate_sha,
            head_ref=context.original_head_ref,
            temp_root=temp_root,
        )
        if evidence["summary"].get("tested_sha") != context.tested_merge_sha:
            raise PremergeError("security_summary_target_invalid")
    else:
        evidence = {"schema": 1, "status": "previously_verified_exact_attempt"}
    codex_state = _codex_companion_state(
        provenance,
        github_get,
        number=number,
        base_sha=context.original_base_sha,
        candidate_sha=candidate_sha,
        head_ref=context.original_head_ref,
    )
    return context_payload, context, evidence, codex_state, status


def run_premerge(
    *,
    pull_request: int,
    candidate_sha: str,
    merge: bool = False,
    compatibility_probe: Callable[..., Mapping[str, Any]],
    github_get: Callable[..., bytes],
    github_put: Callable[[int, str], bytes],
    candidate: ModuleType,
    provenance: ModuleType,
    parse_dev_ref: Callable[[bytes], str],
) -> dict[str, Any]:
    """Validate the immutable PR/security context and optionally request merge."""
    if type(pull_request) is not int or pull_request <= 0:
        raise PremergeError("pull_request_number_invalid")
    candidate_sha = _sha(candidate_sha, "candidate_sha")
    if type(merge) is not bool:
        raise PremergeError("merge_mode_invalid")
    try:
        compatibility = compatibility_probe(
            candidate_sha=candidate_sha,
            pull_request=pull_request,
            github_get=lambda path, limit: github_get(path, limit),
        )
    except Exception as exc:
        raise PremergeError("production_compatibility_check_failed") from exc
    base_sha = _validate_compatibility_evidence(
        compatibility,
        pull_request=pull_request,
        candidate_sha=candidate_sha,
    )
    with tempfile.TemporaryDirectory(prefix="oldsparky-premerge-") as temporary:
        temp_root = Path(temporary)
        os.chmod(temp_root, 0o700)
        first_context_payload, context, evidence, codex_state, marker = _capture_current_state(
            candidate,
            provenance,
            parse_dev_ref,
            github_get,
            number=pull_request,
            candidate_sha=candidate_sha,
            expected_base_sha=base_sha,
            temp_root=temp_root,
            verify_artifacts=True,
        )
        result: dict[str, Any] = {
            "schema": 1,
            "status": "ready",
            "repository": REPOSITORY,
            "pull_request": pull_request,
            "base_sha": context.original_base_sha,
            "source_head_sha": context.original_source_head_sha,
            "tested_merge_sha": context.tested_merge_sha,
            "security_run_id": context.run_id,
            "security_run_attempt": context.run_attempt,
            "security_context": SECURITY_CONTEXT,
            "security_status_id": marker.get("id"),
            "security_route_class": evidence["route_class"],
            "security_manifest_digest": evidence["manifest_digest"],
            "security_summary_tested_sha": evidence["summary"]["tested_sha"],
            "codex_archive_retention_companion": codex_state,
            "production_compatibility": {
                "host_tools_sha": compatibility["installed_host_tools"]["source_sha"],
                "toolset_version": compatibility["installed_host_tools"]["toolset_version"],
                "manifest_sha256": compatibility["installed_host_tools"]["manifest_sha256"],
            },
            "merge_requested": merge,
            "github_write_performed": False,
        }
        if not merge:
            return result

        # Re-read the authoritative branch, PR, synthetic merge graph, latest
        # run attempt and current status directly before the write.
        try:
            latest_compatibility = compatibility_probe(
                candidate_sha=candidate_sha,
                pull_request=pull_request,
                github_get=lambda path, limit: github_get(path, limit),
            )
        except Exception as exc:
            raise PremergeError("production_compatibility_recheck_failed") from exc
        latest_base = _validate_compatibility_evidence(
            latest_compatibility,
            pull_request=pull_request,
            candidate_sha=candidate_sha,
        )
        if (
            latest_base != base_sha
            or latest_compatibility.get("installed_host_tools")
            != compatibility.get("installed_host_tools")
        ):
            raise PremergeError("production_compatibility_changed_before_write")
        final_temp = temp_root / "final"
        final_temp.mkdir(mode=0o700)
        second_context_payload, second_context, _second_evidence, second_codex_state, second_marker = _capture_current_state(
            candidate,
            provenance,
            parse_dev_ref,
            github_get,
            number=pull_request,
            candidate_sha=candidate_sha,
            expected_base_sha=base_sha,
            temp_root=final_temp,
            verify_artifacts=False,
        )
        if (
            second_context_payload != first_context_payload
            or second_context.tested_merge_sha != context.tested_merge_sha
            or second_codex_state != codex_state
            or second_marker.get("id") != marker.get("id")
        ):
            raise PremergeError("premerge_context_changed_before_write")
        try:
            put_raw = github_put(pull_request, candidate_sha)
        except Exception as exc:
            raise PremergeError("merge_api_request_failed_ambiguous") from exc
        put_result = _decode_json(put_raw, maximum=16 * 1024)
        merged_sha = _sha(put_result.get("sha"), "merged_sha")
        if put_result.get("merged") is not True:
            raise PremergeError("merge_api_did_not_confirm_merge")
        post_pr = _get_json(
            github_get,
            f"repos/{REPOSITORY}/pulls/{pull_request}",
            maximum=PR_LIMIT,
        )
        if (
            post_pr.get("state") != "closed"
            or post_pr.get("merged") is not True
            or post_pr.get("merge_commit_sha") != merged_sha
            or not isinstance(post_pr.get("head"), Mapping)
            or post_pr["head"].get("sha") != candidate_sha
            or not isinstance(post_pr.get("base"), Mapping)
            or post_pr["base"].get("ref") != DEFAULT_BRANCH
            or not isinstance(post_pr["base"].get("repo"), Mapping)
            or post_pr["base"]["repo"].get("full_name") != REPOSITORY
        ):
            raise PremergeError("merge_applied_but_pull_request_identity_invalid")
        merged_commit = _get_json(
            github_get,
            f"repos/{REPOSITORY}/commits/{merged_sha}",
            maximum=JSON_LIMIT,
        )
        try:
            parent_rows = merged_commit.get("parents")
            tree_row = merged_commit.get("commit", {}).get("tree")
            actual_parents = tuple(row["sha"] for row in parent_rows)
            actual_tree = tree_row["sha"]
        except (AttributeError, KeyError, TypeError) as exc:
            raise PremergeError("merge_applied_but_commit_identity_invalid") from exc
        if (
            merged_commit.get("sha") != merged_sha
            or actual_parents != (context.original_base_sha, context.original_source_head_sha)
            or actual_tree != context.tested_tree_sha
        ):
            raise PremergeError("merge_applied_but_commit_identity_invalid")
        result.update(
            {
                "status": "merged",
                "github_write_performed": True,
                "merge_commit_sha": merged_sha,
            }
        )
        return result


def _validate_compatibility_evidence(
    evidence: object,
    *,
    pull_request: int,
    candidate_sha: str,
) -> str:
    if (
        not isinstance(evidence, Mapping)
        or evidence.get("status") != "ready"
        or evidence.get("mode") != "pull_request"
        or evidence.get("pull_request_number") != pull_request
        or evidence.get("candidate_sha") != candidate_sha
        or evidence.get("mutations_authorized") is not False
        or not isinstance(evidence.get("installed_host_tools"), Mapping)
    ):
        raise PremergeError("production_compatibility_evidence_invalid")
    base_sha = _sha(evidence.get("expected_base_sha"), "expected_base_sha")
    if evidence.get("observed_dev_sha") != base_sha:
        raise PremergeError("production_compatibility_base_binding_invalid")
    return base_sha


def _arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pull-request", required=True)
    parser.add_argument("--candidate-sha", required=True)
    parser.add_argument(
        "--merge",
        action="store_true",
        help="request GitHub merge after a fresh successful check; default is read-only",
    )
    args = parser.parse_args(argv)
    if PR_RE.fullmatch(args.pull_request) is None:
        parser.error("pull request number must be a positive decimal integer")
    if SHA_RE.fullmatch(args.candidate_sha) is None:
        parser.error("candidate SHA must be forty lowercase hexadecimal characters")
    args.pull_request = int(args.pull_request)
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        if os.geteuid() != 0:
            raise PremergeError("trusted_premerge_requires_root")
        if Path(__file__).resolve().parent != COMMON_ROOT or Path(__file__).is_symlink():
            raise PremergeError("trusted_premerge_path_invalid")
        verify_install_manifest(COMMON_ROOT, owner=0, group=0)
        args = _arguments(argv)
        compatibility = _trusted_compatibility_module(COMMON_ROOT)
        candidate, provenance = _load_trusted_candidate(COMMON_ROOT)
        github_get = _github_get_factory(compatibility)
        _gh_auth(compatibility)
        github_put = _github_put_factory(compatibility)
        result = run_premerge(
            pull_request=args.pull_request,
            candidate_sha=args.candidate_sha,
            merge=args.merge,
            compatibility_probe=compatibility.run_probe,
            github_get=github_get,
            github_put=github_put,
            candidate=candidate,
            provenance=provenance,
            parse_dev_ref=compatibility.parse_dev_ref,
        )
    except SystemExit as exc:
        return int(exc.code or 0)
    except (PremergeError, OSError, ValueError, TypeError, KeyError) as exc:
        reason = str(exc) if isinstance(exc, PremergeError) else "premerge_input_invalid"
        print(f"PREMERGE_RELEASE schema=1 status=failed reason={reason}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
