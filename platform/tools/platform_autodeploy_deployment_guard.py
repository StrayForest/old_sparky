#!/usr/bin/env python3
"""Classify exact-source production attempts before AUTO dispatches a child."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import stat
import sys
import time
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

REPOSITORY = "StrayForest/old_sparky"
WORKFLOW_PATH = ".github/workflows/platform-production-deploy.yml"
WORKFLOW_NAME = "Platform production deploy"
API_ORIGIN = "https://api.github.com"
PAGE_SIZE = 100
PAGE_LIMIT = 100
RUN_ROW_LIMIT = PAGE_SIZE * PAGE_LIMIT
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DISPATCH_RESPONSE_MAX_BYTES = 4096
DISPATCH_VISIBILITY_TIMEOUT_SECONDS = 90
DISPATCH_VISIBILITY_POLL_SECONDS = 3
COMPLETED_NON_SUCCESS = frozenset(
    {
        "failure",
        "cancelled",
        "timed_out",
        "action_required",
        "skipped",
        "neutral",
        "stale",
        "startup_failure",
    }
)

_PROVENANCE_MODULE: ModuleType | None = None


class DeploymentGuardError(ValueError):
    """The API snapshot is incomplete or cannot authorize AUTO dispatch."""


class ApiReader(Protocol):
    def get_json(self, path: str, *, query: Mapping[str, str] | None = None) -> object: ...


def _load_provenance_module(tools_dir: Path, *, require_workspace: bool) -> ModuleType:
    global _PROVENANCE_MODULE

    try:
        candidate_dir = tools_dir.absolute()
        candidate_metadata = candidate_dir.lstat()
        script_path = Path(__file__).resolve(strict=True)
        provenance_path = candidate_dir / "platform_workflow_provenance.py"
        provenance_metadata = provenance_path.lstat()
        if (
            stat.S_ISLNK(candidate_metadata.st_mode)
            or not stat.S_ISDIR(candidate_metadata.st_mode)
            or candidate_dir.resolve(strict=True) != script_path.parent
            or stat.S_ISLNK(provenance_metadata.st_mode)
            or not stat.S_ISREG(provenance_metadata.st_mode)
            or provenance_metadata.st_nlink != 1
        ):
            raise DeploymentGuardError("trusted workflow tools directory is invalid")
        if require_workspace:
            workspace_value = os.environ.get("GITHUB_WORKSPACE", "")
            if not workspace_value:
                raise DeploymentGuardError("trusted checkout root is missing")
            workspace = Path(workspace_value).resolve(strict=True)
            expected_dir = workspace / "platform" / "tools"
            if (
                candidate_dir != expected_dir
                or expected_dir.is_symlink()
                or expected_dir.resolve(strict=True) != script_path.parent
            ):
                raise DeploymentGuardError(
                    "trusted tools directory is outside the checked-out source"
                )
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, DeploymentGuardError):
            raise
        raise DeploymentGuardError("trusted workflow tools directory is unavailable") from None

    if _PROVENANCE_MODULE is not None:
        existing_path = Path(str(getattr(_PROVENANCE_MODULE, "__file__", ""))).resolve()
        if existing_path != provenance_path.resolve(strict=True):
            raise DeploymentGuardError("trusted workflow provenance module changed identity")
        return _PROVENANCE_MODULE

    module_name = "_oldsparky_autodeploy_workflow_provenance"
    spec = importlib.util.spec_from_file_location(module_name, provenance_path)
    if spec is None or spec.loader is None:
        raise DeploymentGuardError("trusted workflow provenance module cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except (ImportError, OSError, SyntaxError, ValueError):
        sys.modules.pop(spec.name, None)
        raise DeploymentGuardError("trusted workflow provenance module cannot be loaded") from None
    _PROVENANCE_MODULE = module
    return module


def _provenance_module() -> ModuleType:
    if _PROVENANCE_MODULE is not None:
        return _PROVENANCE_MODULE
    # Pure unit tests import this module through the repository package. The
    # production CLI always supplies and validates this same directory.
    return _load_provenance_module(Path(__file__).resolve().parent, require_workspace=False)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise DeploymentGuardError("GitHub API response has duplicate JSON keys")
        result[key] = value
    return result


class GitHubApi:
    """Small, bounded, no-retry GitHub REST reader for this trusted guard."""

    def __init__(self, *, token: str, api_url: str, repository: str) -> None:
        parsed = urlsplit(api_url)
        if (
            repository != REPOSITORY
            or parsed.scheme != "https"
            or parsed.netloc != "api.github.com"
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or not token
            or len(token) > 4096
            or not token.isascii()
            or any(character.isspace() for character in token)
        ):
            raise DeploymentGuardError("GitHub API identity or authorization is invalid")
        self._token = token
        self._api_url = API_ORIGIN

    def get_json(self, path: str, *, query: Mapping[str, str] | None = None) -> object:
        if not path.startswith("/repos/StrayForest/old_sparky/") or ".." in path.split("/"):
            raise DeploymentGuardError("GitHub API path is outside the release repository")
        url = self._api_url + path
        if query:
            url += "?" + urlencode(query)
        request = Request(
            url,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "OldSparky-AUTO-deployment-guard",
            },
            method="GET",
        )
        try:
            with urlopen(request, timeout=20) as response:
                final = urlsplit(response.geturl())
                if (
                    response.status != 200
                    or final.scheme != "https"
                    or final.netloc != "api.github.com"
                ):
                    raise DeploymentGuardError("GitHub API response identity is invalid")
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except DeploymentGuardError:
            raise
        except (HTTPError, URLError, TimeoutError, OSError):
            raise DeploymentGuardError("GitHub API request failed; AUTO dispatch is refused") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise DeploymentGuardError("GitHub API response exceeds its bound")
        try:
            return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            raise DeploymentGuardError("GitHub API response is malformed") from None


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value <= 0 or len(str(value)) > 32:
        raise DeploymentGuardError(f"production run {label} is malformed")
    return value


def _collect(
    api: ApiReader,
    path: str,
    *,
    query: Mapping[str, str],
    collection_key: str,
    array_rows_limit: int = RUN_ROW_LIMIT,
) -> list[Mapping[str, Any]]:
    provenance = _provenance_module()
    try:
        rows = provenance.collect_github_api_pages(
            lambda page: api.get_json(
                path,
                query={**query, "per_page": str(PAGE_SIZE), "page": str(page)},
            ),
            collection_key=collection_key,
            rows_limit=array_rows_limit,
            page_limit=PAGE_LIMIT,
            page_size=PAGE_SIZE,
        )
    except provenance.ProvenanceError as exc:
        raise DeploymentGuardError("GitHub API pagination is incomplete or malformed") from exc
    seen: set[int] = set()
    for row in rows:
        row_id = _positive_int(row.get("id"), "row ID")
        if row_id in seen:
            raise DeploymentGuardError("GitHub API pages contain duplicate production IDs")
        seen.add(row_id)
    return rows


def _run_projection(row: Mapping[str, Any]) -> tuple[object, ...]:
    repository = row.get("repository")
    full_name = repository.get("full_name") if isinstance(repository, Mapping) else None
    return tuple(
        row.get(field)
        for field in (
            "id",
            "run_attempt",
            "workflow_id",
            "path",
            "name",
            "display_title",
            "event",
            "head_branch",
            "head_sha",
            "status",
            "conclusion",
            "html_url",
        )
    ) + (full_name,)


def _validate_run_rows(
    rows: list[Mapping[str, Any]],
    *,
    workflow: Mapping[str, Any],
    target_sha: str,
) -> None:
    provenance = _provenance_module()
    seen_run_ids: set[int] = set()
    for row in rows:
        run_id = _positive_int(row.get("id"), "run ID")
        attempt = _positive_int(row.get("run_attempt"), "run attempt")
        if run_id in seen_run_ids:
            raise DeploymentGuardError("production run listing has duplicate run IDs")
        seen_run_ids.add(run_id)
        try:
            provenance.validate_deployment_run_identity(
                workflow,
                row,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_target_sha=target_sha,
            )
        except provenance.ProvenanceError as exc:
            raise DeploymentGuardError("production run listing is not source-bound") from exc
        status = row.get("status")
        if status in provenance.ACTIVE_WORKFLOW_RUN_STATUSES:
            if row.get("conclusion") is not None:
                raise DeploymentGuardError("active production run has a terminal conclusion")
        elif status == "completed":
            conclusion = row.get("conclusion")
            if conclusion != "success" and conclusion not in COMPLETED_NON_SUCCESS:
                raise DeploymentGuardError("completed production run conclusion is malformed")
        else:
            raise DeploymentGuardError("production run has an unknown lifecycle state")


def _list_deployment_runs(
    api: ApiReader,
    *,
    target_sha: str,
    workflow_id: int,
) -> list[Mapping[str, Any]]:
    rows = _collect(
        api,
        f"/repos/{REPOSITORY}/actions/workflows/platform-production-deploy.yml/runs",
        query={"event": "workflow_dispatch", "branch": "dev", "head_sha": target_sha},
        collection_key="workflow_runs",
    )
    # Validate all rows, not just the first page or a guessed latest run.
    _validate_run_rows(rows, workflow={"id": workflow_id, "path": WORKFLOW_PATH, "name": WORKFLOW_NAME}, target_sha=target_sha)
    return rows


def _same_run_listing(
    first: list[Mapping[str, Any]], second: list[Mapping[str, Any]]
) -> bool:
    return sorted((_run_projection(row) for row in first), key=lambda row: row[0]) == sorted(
        (_run_projection(row) for row in second), key=lambda row: row[0]
    )


def exact_deployment_disposition(
    api: ApiReader,
    *,
    target_sha: str,
    now: datetime | None = None,
) -> str:
    """Return ``active``, ``success`` or ``none`` from a complete exact-SHA scan."""

    provenance = _provenance_module()
    if re.fullmatch(r"[0-9a-f]{40}", target_sha) is None:
        raise DeploymentGuardError("target source SHA is malformed")
    workflow = _production_workflow(api)
    workflow_id = _positive_int(workflow.get("id"), "workflow ID")

    first = _list_deployment_runs(api, target_sha=target_sha, workflow_id=workflow_id)
    second = _list_deployment_runs(api, target_sha=target_sha, workflow_id=workflow_id)
    if not _same_run_listing(first, second):
        raise DeploymentGuardError("production run listing changed during the exact-SHA check")

    for listed in second:
        run_id = _positive_int(listed.get("id"), "run ID")
        attempt = _positive_int(listed.get("run_attempt"), "run attempt")
        run = api.get_json(
            f"/repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}"
        )
        if not isinstance(run, Mapping):
            raise DeploymentGuardError("exact production attempt metadata is malformed")
        try:
            provenance.validate_deployment_run_identity(
                workflow,
                run,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_target_sha=target_sha,
            )
        except provenance.ProvenanceError as exc:
            raise DeploymentGuardError("exact production attempt identity changed") from exc
        if run.get("status") in provenance.ACTIVE_WORKFLOW_RUN_STATUSES:
            try:
                provenance.validate_active_deployment_run(
                    workflow,
                    run,
                    expected_run_id=run_id,
                    expected_attempt=attempt,
                    expected_target_sha=target_sha,
                )
            except provenance.ProvenanceError as exc:
                raise DeploymentGuardError("active exact-SHA production attempt is malformed") from exc
            return "active"
        if run.get("status") != "completed":
            raise DeploymentGuardError("exact production attempt has an unknown lifecycle state")
        conclusion = run.get("conclusion")
        if conclusion in COMPLETED_NON_SUCCESS:
            continue
        if conclusion != "success":
            raise DeploymentGuardError("completed exact production attempt conclusion is malformed")

        jobs = _collect(
            api,
            f"/repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}/jobs",
            query={},
            collection_key="jobs",
        )
        statuses = _collect(
            api,
            f"/repos/{REPOSITORY}/commits/{target_sha}/statuses",
            query={},
            collection_key="statuses",
        )
        try:
            if provenance.validate_deployment_event(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_target_sha=target_sha,
                now=now,
            ):
                return "success"
        except provenance.ProvenanceError as exc:
            raise DeploymentGuardError("successful production attempt lacks exact deploy proof") from exc
    return "none"


def _production_workflow(api: ApiReader) -> Mapping[str, Any]:
    workflow = api.get_json(f"/repos/{REPOSITORY}/actions/workflows/platform-production-deploy.yml")
    if (
        not isinstance(workflow, Mapping)
        or _positive_int(workflow.get("id"), "workflow ID") <= 0
        or workflow.get("path") != WORKFLOW_PATH
        or workflow.get("name") != WORKFLOW_NAME
    ):
        raise DeploymentGuardError("production workflow metadata is not canonical")
    return workflow


def _dispatch_response_identity(response: object) -> tuple[int, str, str]:
    if not isinstance(response, Mapping) or set(response) != {
        "workflow_run_id",
        "run_url",
        "html_url",
    }:
        raise DeploymentGuardError("workflow dispatch response is malformed")
    run_id = _positive_int(response.get("workflow_run_id"), "dispatch response run ID")
    run_url = f"https://api.github.com/repos/{REPOSITORY}/actions/runs/{run_id}"
    html_url = f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"
    if response.get("run_url") != run_url or response.get("html_url") != html_url:
        raise DeploymentGuardError(
            "workflow dispatch response URLs do not bind the returned run ID"
        )
    return run_id, run_url, html_url


def confirm_dispatched_run_visibility(
    api: ApiReader,
    response: object,
    *,
    target_sha: str,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    timeout_seconds: int = DISPATCH_VISIBILITY_TIMEOUT_SECONDS,
    poll_interval_seconds: int = DISPATCH_VISIBILITY_POLL_SECONDS,
) -> str:
    """Confirm the returned child ID is visible through AUTO's exact-SHA run list.

    This is a positive visibility acknowledgement. A missing row is never
    treated as evidence that no child exists; it only permits another GET
    within the fixed deadline. The caller must not repeat the dispatch POST.
    """

    provenance = _provenance_module()
    if re.fullmatch(r"[0-9a-f]{40}", target_sha) is None:
        raise DeploymentGuardError("target source SHA is malformed")
    if (
        type(timeout_seconds) is not int
        or timeout_seconds < 0
        or timeout_seconds > 120
        or type(poll_interval_seconds) is not int
        or poll_interval_seconds < 1
        or poll_interval_seconds > 10
    ):
        raise DeploymentGuardError("workflow visibility wait bounds are invalid")
    run_id, _, _ = _dispatch_response_identity(response)
    workflow = _production_workflow(api)
    deadline = monotonic() + timeout_seconds
    list_path = f"/repos/{REPOSITORY}/actions/workflows/platform-production-deploy.yml/runs"
    query = {
        "event": "workflow_dispatch",
        "branch": "dev",
        "head_sha": target_sha,
        "per_page": str(PAGE_SIZE),
        "page": "1",
    }

    while True:
        page = api.get_json(list_path, query=query)
        if not isinstance(page, Mapping):
            raise DeploymentGuardError("production run visibility response is malformed")
        total_count = page.get("total_count")
        rows = page.get("workflow_runs")
        if (
            type(total_count) is not int
            or total_count < 0
            or total_count > RUN_ROW_LIMIT
            or not isinstance(rows, list)
            or len(rows) > PAGE_SIZE
            or any(not isinstance(row, Mapping) for row in rows)
        ):
            raise DeploymentGuardError("production run visibility page is malformed")
        typed_rows = [row for row in rows if isinstance(row, Mapping)]
        if len(typed_rows) != len(rows) or len(typed_rows) > total_count:
            raise DeploymentGuardError("production run visibility page is inconsistent")
        _validate_run_rows(
            typed_rows,
            workflow=workflow,
            target_sha=target_sha,
        )
        matching = [
            row
            for row in typed_rows
            if _positive_int(row.get("id"), "run ID") == run_id
        ]
        if len(matching) > 1:
            raise DeploymentGuardError("production run visibility page duplicates the returned ID")
        if matching:
            listed = matching[0]
            attempt = _positive_int(listed.get("run_attempt"), "run attempt")
            if attempt != 1:
                raise DeploymentGuardError("new workflow dispatch returned a noninitial attempt")
            run = api.get_json(f"/repos/{REPOSITORY}/actions/runs/{run_id}")
            if not isinstance(run, Mapping):
                raise DeploymentGuardError("visible production run details are malformed")
            try:
                provenance.validate_deployment_run_identity(
                    workflow,
                    run,
                    expected_run_id=run_id,
                    expected_attempt=attempt,
                    expected_target_sha=target_sha,
                )
                if run.get("status") in provenance.ACTIVE_WORKFLOW_RUN_STATUSES:
                    attempt_url = provenance.validate_active_deployment_run(
                        workflow,
                        run,
                        expected_run_id=run_id,
                        expected_attempt=attempt,
                        expected_target_sha=target_sha,
                    )
                elif (
                    run.get("status") == "completed"
                    and (
                        run.get("conclusion") == "success"
                        or run.get("conclusion") in COMPLETED_NON_SUCCESS
                    )
                ):
                    attempt_url = provenance.canonical_attempt_url(
                        run,
                        expected_run_id=run_id,
                        expected_attempt=attempt,
                    )
                else:
                    raise DeploymentGuardError(
                        "visible production run has an unknown lifecycle state"
                    )
            except provenance.ProvenanceError as exc:
                raise DeploymentGuardError("returned production run identity is not exact") from exc
            return attempt_url

        remaining = deadline - monotonic()
        if remaining <= 0:
            raise DeploymentGuardError("returned production run is not visible in the exact-SHA list")
        sleep(min(poll_interval_seconds, remaining))


def _read_dispatch_response(path: Path) -> object:
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size <= 0
            or metadata.st_size > DISPATCH_RESPONSE_MAX_BYTES
        ):
            raise DeploymentGuardError("workflow dispatch response file is invalid")
        with os.fdopen(descriptor, "rb", closefd=True) as response_file:
            descriptor = -1
            raw = response_file.read(DISPATCH_RESPONSE_MAX_BYTES + 1)
    except DeploymentGuardError:
        raise
    except OSError:
        raise DeploymentGuardError("workflow dispatch response file is unavailable") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) != metadata.st_size or len(raw) > DISPATCH_RESPONSE_MAX_BYTES:
        raise DeploymentGuardError("workflow dispatch response file changed while reading")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise DeploymentGuardError("workflow dispatch response is malformed") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed exact-SHA production attempt guard for AUTO"
    )
    parser.add_argument("--trusted-tools-dir", type=Path, required=True)
    response_mode = parser.add_mutually_exclusive_group()
    response_mode.add_argument("--confirm-dispatch-response", type=Path)
    response_mode.add_argument("--return-dispatch-id", type=Path)
    args = parser.parse_args(argv)
    try:
        _load_provenance_module(
            args.trusted_tools_dir,
            require_workspace=True,
        )
        api = GitHubApi(
            token=os.environ.get("GH_TOKEN", ""),
            api_url=os.environ.get("GITHUB_API_URL", ""),
            repository=os.environ.get("GITHUB_REPOSITORY", ""),
        )
        target_sha = os.environ.get("TARGET_SHA", "")
        if args.confirm_dispatch_response is not None:
            response = _read_dispatch_response(args.confirm_dispatch_response)
            confirm_dispatched_run_visibility(api, response, target_sha=target_sha)
            print("visible")
        elif args.return_dispatch_id is not None:
            response = _read_dispatch_response(args.return_dispatch_id)
            run_id, _, _ = _dispatch_response_identity(response)
            print(run_id)
        else:
            print(exact_deployment_disposition(api, target_sha=target_sha))
        return 0
    except (ImportError, OSError, ValueError):
        print("exact-SHA production deployment guard failed closed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
