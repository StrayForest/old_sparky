#!/usr/bin/env python3
"""Run the trusted, read-only production compatibility probe before a merge."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time
from types import ModuleType
from typing import Any


REPOSITORY = "StrayForest/old_sparky"
REF_PATH = f"repos/{REPOSITORY}/git/ref/heads/dev"
PULL_PATH_PREFIX = f"repos/{REPOSITORY}/pulls/"
REF_RESPONSE_LIMIT = 64 * 1024
PULL_RESPONSE_LIMIT = 512 * 1024
API_TIMEOUT_SECONDS = 20
HOST_PROBE_TIMEOUT_SECONDS = 45
APP_ROOT = Path("/opt/oldsparky/platform")
HOST_TOOLS_ROOT = APP_ROOT / "shared/host-tools"
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
PR_NUMBER_RE = re.compile(r"[1-9][0-9]{0,9}\Z")
SUPPORTED_INSTALLED_TOOLSETS = frozenset(
    {"production-host-tools-v4", "production-host-tools-v5"}
)
MEMBER_COUNTS = {
    "production-host-tools-v4": 17,
    "production-host-tools-v5": 45,
}


class CompatibilityError(ValueError):
    """A bounded pre-merge production compatibility refusal."""


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _decode_object(raw: bytes, *, limit: int) -> dict[str, Any]:
    if not isinstance(raw, bytes) or not raw or len(raw) > limit:
        raise CompatibilityError("api_response_size_invalid")
    try:
        payload = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_strict_object
        )
    except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise CompatibilityError("api_response_json_invalid") from exc
    if not isinstance(payload, dict):
        raise CompatibilityError("api_response_shape_invalid")
    return payload


def parse_dev_ref(raw: bytes) -> str:
    """Parse only the compact GitHub ``refs/heads/dev`` commit object."""
    payload = _decode_object(raw, limit=REF_RESPONSE_LIMIT)
    if (
        set(payload) != {"ref", "node_id", "url", "object"}
        or payload.get("ref") != "refs/heads/dev"
        or not isinstance(payload.get("node_id"), str)
        or not payload["node_id"]
        or len(payload["node_id"]) > 256
        or not isinstance(payload.get("url"), str)
        or len(payload["url"]) > 512
    ):
        raise CompatibilityError("dev_ref_identity_invalid")
    obj = payload.get("object")
    if (
        not isinstance(obj, dict)
        or set(obj) != {"type", "sha", "url"}
        or obj.get("type") != "commit"
        or not isinstance(obj.get("url"), str)
        or len(obj["url"]) > 512
    ):
        raise CompatibilityError("dev_ref_object_invalid")
    sha = obj.get("sha")
    if not isinstance(sha, str) or SHA_RE.fullmatch(sha) is None:
        raise CompatibilityError("dev_ref_sha_invalid")
    return sha


def validate_pull_request(
    raw: bytes,
    *,
    pull_request: int,
    candidate_sha: str,
    current_dev_sha: str,
) -> dict[str, str | int]:
    """Bind an open PR's exact head and base to the authoritative dev ref."""
    payload = _decode_object(raw, limit=PULL_RESPONSE_LIMIT)
    base = payload.get("base")
    head = payload.get("head")
    if (
        type(payload.get("number")) is not int
        or payload.get("number") != pull_request
        or payload.get("state") != "open"
        or payload.get("draft") is not False
        or not isinstance(base, dict)
        or not isinstance(head, dict)
    ):
        raise CompatibilityError("pull_request_state_invalid")
    base_repo = base.get("repo")
    head_repo = head.get("repo")
    if (
        base.get("ref") != "dev"
        or not isinstance(base_repo, dict)
        or base_repo.get("full_name") != REPOSITORY
        or not isinstance(base.get("sha"), str)
        or base.get("sha") != current_dev_sha
        or head.get("sha") != candidate_sha
        or not isinstance(head_repo, dict)
        or not isinstance(head_repo.get("full_name"), str)
        or not head_repo.get("full_name")
    ):
        raise CompatibilityError("pull_request_source_binding_invalid")
    return {
        "number": pull_request,
        "base_sha": current_dev_sha,
        "candidate_sha": candidate_sha,
    }


def _checked_sha(value: str, *, label: str) -> str:
    if not isinstance(value, str) or SHA_RE.fullmatch(value) is None:
        raise CompatibilityError(f"{label}_invalid")
    return value


def _strict_bytes(path: Path, *, max_bytes: int, owner: int = 0) -> bytes:
    descriptor = -1
    try:
        before_path = path.lstat()
        if (
            not stat.S_ISREG(before_path.st_mode)
            or stat.S_ISLNK(before_path.st_mode)
            or before_path.st_uid != owner
            or before_path.st_gid != 0
            or before_path.st_nlink != 1
            or before_path.st_size < 0
            or before_path.st_size > max_bytes
            or stat.S_IMODE(before_path.st_mode) & 0o022
        ):
            raise CompatibilityError("installed_snapshot_file_metadata_invalid")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != (before_path.st_dev, before_path.st_ino):
            raise CompatibilityError("installed_snapshot_file_changed")
        value = bytearray()
        while len(value) <= max_bytes:
            chunk = os.read(descriptor, min(65536, max_bytes + 1 - len(value)))
            if not chunk:
                break
            value.extend(chunk)
        after = os.fstat(descriptor)
        after_path = path.lstat()
        if (
            len(value) != opened.st_size
            or len(value) > max_bytes
            or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_nlink)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns, opened.st_nlink)
            or (after_path.st_dev, after_path.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise CompatibilityError("installed_snapshot_file_changed")
        return bytes(value)
    except CompatibilityError:
        raise
    except OSError as exc:
        raise CompatibilityError("installed_snapshot_file_unavailable") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _trusted_directory_metadata(
    metadata: os.stat_result,
    *,
    owner: int,
    group: int,
    expected_mode: int | None = None,
) -> bool:
    mode = stat.S_IMODE(metadata.st_mode)
    return (
        stat.S_ISDIR(metadata.st_mode)
        and not stat.S_ISLNK(metadata.st_mode)
        and metadata.st_uid == owner
        and metadata.st_gid == group
        and not metadata.st_mode & 0o7000
        and not mode & 0o022
        and (expected_mode is None or mode == expected_mode)
    )


def _verified_current_release() -> tuple[Path, dict[str, Any], tuple[int, int]]:
    """Resolve a stable root-owned current release as the trusted verifier source."""
    if os.geteuid() != 0:
        raise CompatibilityError("production_probe_requires_root")
    try:
        root_meta = APP_ROOT.lstat()
        pointer = APP_ROOT / "current"
        pointer_meta = pointer.lstat()
        release = pointer.resolve(strict=True)
        releases_path = APP_ROOT / "releases"
        releases_meta = releases_path.lstat()
        releases_root = releases_path.resolve(strict=True)
        release_meta = release.lstat()
    except OSError as exc:
        raise CompatibilityError("installed_release_unavailable") from exc
    if (
        not _trusted_directory_metadata(root_meta, owner=0, group=0)
        or not stat.S_ISLNK(pointer_meta.st_mode)
        or pointer_meta.st_uid != 0
        or pointer_meta.st_gid != 0
        or pointer_meta.st_nlink != 1
        or pointer_meta.st_mode & 0o7000
        or not _trusted_directory_metadata(
            releases_meta,
            owner=0,
            group=0,
            expected_mode=0o755,
        )
        or releases_root != releases_path
        or release.parent != releases_root
        or not _trusted_directory_metadata(release_meta, owner=0, group=0)
    ):
        raise CompatibilityError("installed_release_metadata_invalid")
    release_raw = _strict_bytes(release / "RELEASE.json", max_bytes=512 * 1024)
    try:
        release_info = json.loads(release_raw.decode("utf-8"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise CompatibilityError("installed_release_manifest_invalid") from exc
    if (
        not isinstance(release_info, dict)
        or release_info.get("release_slug") != release.name
        or not isinstance(release_info.get("source_git_commit"), str)
        or SHA_RE.fullmatch(release_info["source_git_commit"]) is None
    ):
        raise CompatibilityError("installed_release_identity_invalid")
    identity = (pointer_meta.st_dev, pointer_meta.st_ino)
    return release, release_info, identity


def _read_manifest(path: Path, *, limit: int) -> tuple[dict[str, Any], bytes]:
    raw = _strict_bytes(path, max_bytes=limit)
    try:
        payload = json.loads(raw.decode("ascii"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise CompatibilityError("installed_snapshot_manifest_invalid") from exc
    if not isinstance(payload, dict):
        raise CompatibilityError("installed_snapshot_manifest_invalid")
    return payload, raw


def _trusted_tool_modules(release: Path) -> tuple[Any, Any, Any]:
    tools_dir = release / "tools"
    try:
        tools_meta = tools_dir.lstat()
    except OSError as exc:
        raise CompatibilityError("installed_verifier_unavailable") from exc
    if (
        not stat.S_ISDIR(tools_meta.st_mode)
        or stat.S_ISLNK(tools_meta.st_mode)
        or tools_meta.st_uid != 0
        or tools_meta.st_gid != 0
        or tools_meta.st_mode & 0o022
    ):
        raise CompatibilityError("installed_verifier_metadata_invalid")
    for name in (
        "platform_host_tools_pin.py",
        "platform_host_tools_bundle.py",
        "platform_host_tools_installed_check.py",
    ):
        _strict_bytes(tools_dir / name, max_bytes=512 * 1024)
    # Compile only the root-owned, immutable current-release source bytes.
    # This avoids the candidate checkout and Python bytecode lookup entirely.
    def load(name: str) -> ModuleType:
        path = tools_dir / f"{name}.py"
        source = _strict_bytes(path, max_bytes=512 * 1024)
        module = ModuleType(name)
        module.__file__ = str(path)
        try:
            exec(compile(source, str(path), "exec", dont_inherit=True), module.__dict__)
        except Exception as exc:
            raise CompatibilityError("installed_verifier_import_failed") from exc
        return module

    bundle = load("platform_host_tools_bundle")
    installed = load("platform_host_tools_installed_check")
    pin = load("platform_host_tools_pin")
    return bundle, installed, pin


def _run_locked_generation_probe(
    *,
    installed: Any,
    bundle: Any,
    pin_module: Any,
    release: Path,
    release_info: dict[str, Any],
) -> dict[str, Any]:
    pin_doc = pin_module._read_release_pin(release)
    host_sha = pin_doc.get("host_tools_sha") if isinstance(pin_doc, dict) else None
    host_sha = _checked_sha(host_sha, label="installed_host_tools_sha")
    try:
        pin_module.validate_release_pin(release, expected_host_tools_sha=host_sha)
    except Exception as exc:
        raise CompatibilityError("installed_host_tools_pin_invalid") from exc
    generation = HOST_TOOLS_ROOT / host_sha
    manifest_path = generation / "manifest.json"
    manifest, manifest_raw = _read_manifest(manifest_path, limit=512 * 1024)
    version = manifest.get("toolset_version")
    if version not in SUPPORTED_INSTALLED_TOOLSETS:
        raise CompatibilityError("installed_bootstrap_version_unsupported")
    declared_versions = {
        layout.get("toolset_version")
        for layout in getattr(bundle, "SUPPORTED_LAYOUTS", ())
        if isinstance(layout, dict)
    }
    lock_source = getattr(installed, "LOCKED_FINAL_CHECK", "")
    if (
        not SUPPORTED_INSTALLED_TOOLSETS.issubset(declared_versions)
        or '"production-host-tools-v4": 17' not in lock_source
        or '"production-host-tools-v5": 45' not in lock_source
    ):
        raise CompatibilityError("installed_bootstrap_validator_support_incomplete")
    try:
        checked = bundle._validate_manifest(
            manifest,
            host_sha,
            bundle._layout_from_manifest(manifest),
        )
        bundle.verify_installed_generation(
            generation,
            expected_source_sha=host_sha,
            expected_toolset_version=version,
        )
    except Exception as exc:
        raise CompatibilityError("installed_host_tools_manifest_invalid") from exc
    raw_capabilities = bundle._read_installed_member(
        generation / "capabilities.txt",
        expected_mode=0o444,
        expected_uid=0,
        expected_gid=0,
    )
    members = [
        {"name": record["path"], "sha256": record["sha256"], "mode": record["mode"]}
        for record in checked["files"]
        if record["path"] != "capabilities.txt"
    ]
    members.extend(
        (
            {"name": "manifest.json", "sha256": hashlib.sha256(manifest_raw).hexdigest(), "mode": 0o444},
            {"name": "capabilities.txt", "sha256": hashlib.sha256(raw_capabilities).hexdigest(), "mode": 0o444},
        )
    )
    payload = {
        "generation": str(generation),
        "source_sha": host_sha,
        "toolset_version": version,
        "manifest_sha256": hashlib.sha256(manifest_raw).hexdigest(),
        "capabilities_sha256": hashlib.sha256(raw_capabilities).hexdigest(),
        "expected_member_count": MEMBER_COUNTS[version],
        "members": members,
    }
    encoded_payload = base64.b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).decode("ascii")
    encoded_code = base64.b64encode(installed.LOCKED_FINAL_CHECK.encode("ascii")).decode("ascii")
    command = [
        "/usr/bin/python3.12",
        "-I",
        "-B",
        "-c",
        f"import base64; exec(base64.b64decode('{encoded_code}'))",
        encoded_payload,
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=HOST_PROBE_TIMEOUT_SECONDS,
            check=False,
            env={
                "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                "PYTHONDONTWRITEBYTECODE": "1",
                "LC_ALL": "C",
            },
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CompatibilityError("installed_bootstrap_probe_unavailable") from exc
    expected = (
        f"HOST_TOOLS_READY schema=1 source_sha={host_sha} "
        f"manifest_sha256={payload['manifest_sha256']}\n"
    ).encode("ascii")
    if result.returncode != 0 or result.stdout != expected:
        raise CompatibilityError("installed_bootstrap_probe_failed")
    after_release, after_info, pointer_identity = _verified_current_release()
    if (
        after_release != release
        or after_info.get("source_git_commit") != release_info.get("source_git_commit")
        or pointer_identity != _current_pointer_identity()
    ):
        raise CompatibilityError("installed_release_changed_during_probe")
    return {
        "source_sha": host_sha,
        "toolset_version": version,
        "manifest_sha256": payload["manifest_sha256"],
        "members_verified": len(members),
        "supported_toolset_versions": sorted(SUPPORTED_INSTALLED_TOOLSETS),
        "locked_generation_probe": "passed",
    }


def _current_pointer_identity() -> tuple[int, int]:
    try:
        metadata = (APP_ROOT / "current").lstat()
    except OSError as exc:
        raise CompatibilityError("installed_release_pointer_unavailable") from exc
    if not stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_gid != 0:
        raise CompatibilityError("installed_release_pointer_invalid")
    return metadata.st_dev, metadata.st_ino


def verify_installed_bootstrap() -> dict[str, Any]:
    release, release_info, pointer_identity = _verified_current_release()
    bundle, installed, pin = _trusted_tool_modules(release)
    evidence = _run_locked_generation_probe(
        installed=installed,
        bundle=bundle,
        pin_module=pin,
        release=release,
        release_info=release_info,
    )
    if _current_pointer_identity() != pointer_identity:
        raise CompatibilityError("installed_release_changed_during_probe")
    return evidence


def validate_installed_bootstrap_evidence(evidence: object) -> dict[str, Any]:
    if not isinstance(evidence, dict):
        raise CompatibilityError("installed_bootstrap_evidence_invalid")
    version = evidence.get("toolset_version")
    sha = evidence.get("source_sha")
    digest = evidence.get("manifest_sha256")
    versions = evidence.get("supported_toolset_versions")
    members = evidence.get("members_verified")
    if (
        version not in SUPPORTED_INSTALLED_TOOLSETS
        or not isinstance(sha, str)
        or SHA_RE.fullmatch(sha) is None
        or not isinstance(digest, str)
        or SHA256_RE.fullmatch(digest) is None
        or versions != sorted(SUPPORTED_INSTALLED_TOOLSETS)
        or type(members) is not int
        or members != MEMBER_COUNTS[version]
        or evidence.get("locked_generation_probe") != "passed"
    ):
        raise CompatibilityError("installed_bootstrap_evidence_invalid")
    return {
        "source_sha": sha,
        "toolset_version": version,
        "manifest_sha256": digest,
        "members_verified": members,
        "supported_toolset_versions": versions,
        "locked_generation_probe": "passed",
    }


def _validate_gh_cli() -> Path:
    gh = Path("/usr/bin/gh")
    try:
        metadata = gh.lstat()
    except OSError as exc:
        raise CompatibilityError("github_cli_unavailable") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) & 0o022
        or not os.access(gh, os.X_OK)
    ):
        raise CompatibilityError("github_cli_metadata_invalid")
    return gh


def _run_bounded_gh(args: list[str], *, limit: int) -> bytes:
    gh = _validate_gh_cli()
    try:
        process = subprocess.Popen(
            [str(gh), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        raise CompatibilityError("github_cli_start_failed") from exc
    if process.stdout is None:
        process.kill()
        process.wait()
        raise CompatibilityError("github_cli_output_unavailable")
    selector = selectors.DefaultSelector()
    output = bytearray()
    deadline = time.monotonic() + API_TIMEOUT_SECONDS
    try:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                process.kill()
                process.wait()
                raise CompatibilityError("github_api_timeout")
            chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(output)))
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > limit:
                process.kill()
                process.wait()
                raise CompatibilityError("api_response_size_invalid")
        try:
            return_code = process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as exc:
            process.kill()
            process.wait()
            raise CompatibilityError("github_api_timeout") from exc
    finally:
        selector.close()
        process.stdout.close()
    if return_code != 0:
        raise CompatibilityError("github_api_request_failed")
    return bytes(output)


def _github_get(path: str, *, limit: int) -> bytes:
    if path != REF_PATH and re.fullmatch(
        re.escape(PULL_PATH_PREFIX) + r"[1-9][0-9]{0,9}", path
    ) is None:
        raise CompatibilityError("github_api_path_invalid")
    gh = _validate_gh_cli()
    try:
        auth = subprocess.run(
            [str(gh), "auth", "status", "--hostname", "github.com"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CompatibilityError("github_authentication_unavailable") from exc
    if auth.returncode != 0:
        raise CompatibilityError("github_authentication_unavailable")
    return _run_bounded_gh(
        [
            "api",
            "--hostname",
            "github.com",
            "--method",
            "GET",
            "--header",
            "Accept: application/vnd.github+json",
            "--header",
            "X-GitHub-Api-Version: 2022-11-28",
            "--header",
            "Cache-Control: no-cache",
            path,
        ],
        limit=limit,
    )


def run_probe(
    *,
    candidate_sha: str,
    expected_base_sha: str | None = None,
    pull_request: int | None = None,
    github_get: Any = _github_get,
    installed_probe: Any = verify_installed_bootstrap,
) -> dict[str, Any]:
    candidate_sha = _checked_sha(candidate_sha, label="candidate_sha")
    if (expected_base_sha is None) == (pull_request is None):
        raise CompatibilityError("probe_mode_invalid")
    if expected_base_sha is not None:
        expected_base_sha = _checked_sha(expected_base_sha, label="expected_base_sha")
    if pull_request is not None and (
        type(pull_request) is not int or pull_request <= 0
    ):
        raise CompatibilityError("pull_request_number_invalid")
    ref_raw = github_get(REF_PATH, limit=REF_RESPONSE_LIMIT)
    observed_base = parse_dev_ref(ref_raw)
    pr_binding: dict[str, str | int] | None = None
    mode = "push"
    if expected_base_sha is not None:
        if observed_base != expected_base_sha:
            raise CompatibilityError("authoritative_dev_base_changed")
    else:
        mode = "pull_request"
        assert pull_request is not None
        pull_raw = github_get(
            f"{PULL_PATH_PREFIX}{pull_request}", limit=PULL_RESPONSE_LIMIT
        )
        pr_binding = validate_pull_request(
            pull_raw,
            pull_request=pull_request,
            candidate_sha=candidate_sha,
            current_dev_sha=observed_base,
        )
        expected_base_sha = observed_base
    if candidate_sha == expected_base_sha:
        raise CompatibilityError("candidate_does_not_advance_base")
    host_tools = validate_installed_bootstrap_evidence(installed_probe())
    result: dict[str, Any] = {
        "schema": 1,
        "status": "ready",
        "mode": mode,
        "repository": REPOSITORY,
        "ref": "refs/heads/dev",
        "expected_base_sha": expected_base_sha,
        "observed_dev_sha": observed_base,
        "candidate_sha": candidate_sha,
        "dev_ref_response_limit_bytes": REF_RESPONSE_LIMIT,
        "dev_ref_shape": "compact_git_ref_commit",
        "authenticated_get_only": True,
        "installed_host_tools": host_tools,
        "mutations_authorized": False,
    }
    if pr_binding is not None:
        result["pull_request_number"] = pr_binding["number"]
    return result


def _arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-sha", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--expected-base-sha")
    mode.add_argument("--pull-request")
    args = parser.parse_args(argv)
    if args.pull_request is not None:
        if PR_NUMBER_RE.fullmatch(args.pull_request) is None:
            parser.error("pull request number must be a positive decimal integer")
        args.pull_request = int(args.pull_request)
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = _arguments(argv)
        result = run_probe(
            candidate_sha=args.candidate_sha,
            expected_base_sha=args.expected_base_sha,
            pull_request=args.pull_request,
        )
    except (CompatibilityError, OSError, ValueError, TypeError, KeyError) as exc:
        reason = str(exc) if isinstance(exc, CompatibilityError) else "probe_input_invalid"
        print(f"PREMERGE_COMPATIBILITY schema=1 status=failed reason={reason}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
