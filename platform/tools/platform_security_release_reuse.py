#!/usr/bin/env python3
"""Fetch one exact reusable release artifact from its successful Security attempt.

GitHub API metadata binds the outer artifact ZIP to the exact trusted dev push,
workflow attempt, producer job, and artifact ID. The ZIP digest and closed
member set are checked before any member is written to disk. The inner release
archive is subsequently validated before extraction by platform_release_reuse.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import zlib
from typing import Any, Protocol


TOOLS_ROOT = Path(__file__).resolve().parent
if str(TOOLS_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOLS_ROOT))

import platform_release_reuse as release_reuse  # noqa: E402
import platform_workflow_provenance as workflow_provenance  # noqa: E402


REPOSITORY = "StrayForest/old_sparky"
SECURITY_WORKFLOW_PATH = ".github/workflows/platform-security.yml"
SECURITY_WORKFLOW_NAME = "Platform security and build"
PRODUCER_JOB_NAME = "Trusted dev immutable release runtime"
PRODUCER_STEP_ORDER = (
    "Run canonical immutable release builder on trusted dev",
    "Create source-bound canonical release reuse manifest",
    "Upload canonical immutable release reuse input",
)
PRODUCER_STEPS = frozenset(PRODUCER_STEP_ORDER)
ARTIFACT_PREFIX = "platform-release-reuse-"
MAX_API_JSON_BYTES = 4 * 1024 * 1024
MAX_JOB_ROWS = 10_000
MAX_ARTIFACT_ROWS = 10_000
MAX_OUTER_ZIP_BYTES = release_reuse.artifact_validator.MAX_ARCHIVE_BYTES + 64 * 1024 * 1024
MAX_MANIFEST_BYTES = release_reuse.MANIFEST_MAX_BYTES
FETCH_DIAGNOSTIC_REASONS = frozenset(
    {
        "inner-manifest-content-mismatch",
        "inner-content-validation",
        *(f"inner-content-{reason}" for reason in release_reuse.DIAGNOSTIC_REASONS),
    }
)


class ReuseFetchError(ValueError):
    """The requested Security run does not provide a trusted reusable archive."""


def _fail(reason: str) -> ReuseFetchError:
    return ReuseFetchError(reason)


def _diagnostic_reason(error: BaseException) -> str:
    if isinstance(error, ReuseFetchError):
        reason = str(error)
        if reason in FETCH_DIAGNOSTIC_REASONS:
            return reason
    return "validation"


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _fail("json-duplicate-key")
        result[key] = value
    return result


def _decode_json(raw: bytes, *, label: str, maximum: int = MAX_API_JSON_BYTES) -> Any:
    if not raw or len(raw) > maximum:
        raise _fail(f"{label}-size")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, ReuseFetchError, RecursionError) as exc:
        raise _fail(f"{label}-invalid") from exc


def _positive_id(value: object, *, label: str) -> str:
    if type(value) is int and value > 0:
        value = str(value)
    if not isinstance(value, str) or release_reuse.RUN_ID.fullmatch(value) is None:
        raise _fail(f"{label}-invalid")
    return value


def _canonical_digest(value: object, *, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        raise _fail(f"{label}-invalid")
    return value


def _same_artifact_identity(left: dict[str, Any], right: dict[str, Any]) -> bool:
    fields = ("id", "name", "size_in_bytes", "digest", "expired", "workflow_run")
    return all(left.get(field) == right.get(field) for field in fields)


def _validate_workflow_run(
    workflow: dict[str, Any],
    run: dict[str, Any],
    *,
    run_id: str,
    attempt: str,
    source_sha: str,
) -> None:
    try:
        workflow_provenance.validate_workflow_run(
            workflow,
            run,
            expected_run_id=int(run_id),
            expected_attempt=int(attempt),
            expected_target_sha=source_sha,
            expected_event="push",
            expected_branch="dev",
            expected_path=SECURITY_WORKFLOW_PATH,
            expected_name=SECURITY_WORKFLOW_NAME,
            server_url="https://github.com",
        )
    except workflow_provenance.ProvenanceError as exc:
        raise _fail("security-run-identity") from exc


def _validate_producer_job(jobs: list[dict[str, Any]]) -> None:
    matches = [job for job in jobs if job.get("name") == PRODUCER_JOB_NAME]
    if len(matches) != 1:
        raise _fail("producer-job-ambiguous")
    job = matches[0]
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        raise _fail("producer-job-unsuccessful")
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps:
        raise _fail("producer-steps-missing")
    matched: dict[str, list[int]] = {}
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise _fail("producer-step-malformed")
        name = step.get("name")
        if name is not None and not isinstance(name, str):
            raise _fail("producer-step-malformed")
        if name in PRODUCER_STEPS:
            matched.setdefault(name, []).append(index)
            if step.get("status") != "completed" or step.get("conclusion") != "success":
                raise _fail("producer-step-unsuccessful")
    if set(matched) != PRODUCER_STEPS or any(len(indices) != 1 for indices in matched.values()):
        raise _fail("producer-proof-steps-incomplete")
    positions = [matched[name][0] for name in PRODUCER_STEP_ORDER]
    if positions != sorted(positions):
        raise _fail("producer-proof-step-order")


def _validate_artifact_metadata(
    artifact: dict[str, Any],
    *,
    artifact_name: str,
    run_id: str,
    attempt: str,
    source_sha: str,
) -> tuple[str, str, int]:
    artifact_id = _positive_id(artifact.get("id"), label="artifact-id")
    digest = _canonical_digest(artifact.get("digest"), label="artifact-digest")
    size = artifact.get("size_in_bytes")
    workflow_run = artifact.get("workflow_run")
    if (
        artifact.get("name") != artifact_name
        or artifact.get("expired") is not False
        or type(size) is not int
        or not 1 <= size <= MAX_OUTER_ZIP_BYTES
        or not isinstance(workflow_run, dict)
            or type(workflow_run.get("id")) is not int
        or workflow_run.get("id") != int(run_id)
        or workflow_run.get("head_sha") != source_sha
        or workflow_run.get("head_branch") != "dev"
        or (
            workflow_run.get("run_attempt") is not None
            and (
                type(workflow_run["run_attempt"]) is not int
                or workflow_run["run_attempt"] != int(attempt)
            )
        )
    ):
        raise _fail("artifact-metadata-binding")
    return artifact_id, digest, size


class Api(Protocol):
    def json(self, path: str) -> Any: ...

    def download(self, path: str, destination: Path, *, maximum_bytes: int) -> None: ...


class GhApi:
    """Use GitHub CLI authentication without exposing tokens in arguments."""

    def __init__(self, repository: str) -> None:
        if repository != REPOSITORY or not os.environ.get("GH_TOKEN"):
            raise _fail("api-environment")
        binary = shutil.which("gh")
        if binary is None:
            raise _fail("gh-unavailable")
        self.binary = str(Path(binary).resolve(strict=True))
        self.repository = repository

    def _invoke(self, path: str, *, stdout: Any, timeout: int) -> None:
        if (
            not path.startswith("repos/" + self.repository + "/")
            or ".." in path.split("/")
            or "\n" in path
            or "\r" in path
        ):
            raise _fail("api-path")
        try:
            result = subprocess.run(
                [self.binary, "api", path],
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=timeout,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": os.environ.get("HOME", "/nonexistent"),
                    "GH_TOKEN": os.environ["GH_TOKEN"],
                    "GH_PAGER": "cat",
                    "NO_COLOR": "1",
                },
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise _fail("api-request") from exc
        if result.returncode != 0:
            raise _fail("api-request")

    def json(self, path: str) -> Any:
        try:
            with tempfile.TemporaryFile(mode="w+b") as output:
                os.fchmod(output.fileno(), 0o600)
                self._invoke(path, stdout=output, timeout=30)
                output.flush()
                output.seek(0, os.SEEK_END)
                size = output.tell()
                if size > MAX_API_JSON_BYTES:
                    raise _fail("api-json-size")
                output.seek(0)
                raw = output.read(MAX_API_JSON_BYTES + 1)
                if len(raw) != size:
                    raise _fail("api-json-read")
                return _decode_json(raw, label="api-json")
        except OSError as exc:
            raise _fail("api-json-file") from exc

    def download(self, path: str, destination: Path, *, maximum_bytes: int) -> None:
        try:
            with destination.open("xb") as output:
                os.fchmod(output.fileno(), 0o600)
                self._invoke(path, stdout=output, timeout=1800)
                output.flush()
                os.fsync(output.fileno())
                if os.fstat(output.fileno()).st_size > maximum_bytes:
                    raise _fail("artifact-download-size")
        except OSError as exc:
            raise _fail("artifact-download") from exc


def _all_pages(api: Api, *, route: str, collection: str, max_rows: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    expected_total: int | None = None
    seen_ids: set[int] = set()
    for page in range(1, 101):
        value = api.json(f"repos/{REPOSITORY}/{route}?per_page=100&page={page}")
        if not isinstance(value, dict):
            raise _fail("api-page-shape")
        page_rows = value.get(collection)
        total = value.get("total_count")
        if (
            not isinstance(page_rows, list)
            or len(page_rows) > 100
            or type(total) is not int
            or not 0 <= total <= max_rows
            or len(rows) + len(page_rows) > max_rows
            or (expected_total is not None and total != expected_total)
        ):
            raise _fail("api-page-invalid")
        expected_total = total
        for row in page_rows:
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0:
                raise _fail("api-row-invalid")
            if row["id"] in seen_ids:
                raise _fail("api-row-duplicate")
            seen_ids.add(row["id"])
            rows.append(row)
        if len(page_rows) < 100:
            break
    else:
        raise _fail("api-pagination-limit")
    if expected_total is None or len(rows) != expected_total:
        raise _fail("api-pagination-incomplete")
    return rows


def _validate_manifest_binding(
    manifest_raw: bytes,
    *,
    repository: str,
    run_id: str,
    attempt: str,
    source_sha: str,
    archive_name: str,
    checksum_raw: bytes,
) -> str:
    manifest = _decode_json(manifest_raw, label="reuse-manifest", maximum=MAX_MANIFEST_BYTES)
    if not isinstance(manifest, dict):
        raise _fail("reuse-manifest-shape")
    release_slug = manifest.get("source_release_slug")
    release_ref = f"gha-runtime-{run_id}-{attempt}"
    if (
        set(manifest) != release_reuse.MANIFEST_KEYS
        or type(manifest.get("schema_version")) is not int
        or manifest.get("schema_version") != release_reuse.MANIFEST_SCHEMA
        or manifest.get("kind") != release_reuse.MANIFEST_KIND
        or manifest.get("repository") != repository
        or manifest.get("source_sha") != source_sha
        or manifest.get("security_run_id") != run_id
        or manifest.get("security_run_attempt") != attempt
        or manifest.get("producer_job") != "release-runtime-real"
        or manifest.get("compression") != "true"
        or manifest.get("python_contract") != "3.12 linux x86_64"
        or not isinstance(release_slug, str)
        or release_reuse.SOURCE_SLUG.fullmatch(release_slug) is None
        or not release_slug.startswith(release_ref + "-")
        or archive_name != f"{release_slug}.tar.gz"
        or manifest.get("source_release_ref") != release_ref
        or not isinstance(manifest.get("source_archive_sha256"), str)
        or release_reuse.SHA64.fullmatch(manifest["source_archive_sha256"]) is None
    ):
        raise _fail("reuse-manifest-binding")
    try:
        checksum_text = checksum_raw.decode("ascii")
    except UnicodeError as exc:
        raise _fail("reuse-checksum-encoding") from exc
    match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9._-]+)\n", checksum_text)
    if match is None or match.group(2) != archive_name or match.group(1) != manifest["source_archive_sha256"]:
        raise _fail("reuse-checksum-shape")
    return release_slug


def _write_zip_member(archive: zipfile.ZipFile, member: zipfile.ZipInfo, destination: Path, *, maximum: int) -> bytes | None:
    if (
        member.is_dir()
        or member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
        or member.flag_bits & 0x1
        or member.file_size < 0
        or member.file_size > maximum
        or member.compress_size < 0
    ):
        raise _fail("outer-member-metadata")
    mode = (member.external_attr >> 16) & 0xFFFF
    kind = stat.S_IFMT(mode)
    if kind not in (0, stat.S_IFREG) or mode & 0o7000:
        raise _fail("outer-member-mode")
    # Reject oversized members before creating the destination or opening a
    # file descriptor. The checksum and manifest are small control inputs.
    retain_bytes = destination.name == "reuse-manifest.json" or destination.name.endswith(".sha256")
    if retain_bytes and member.file_size > maximum:
        raise _fail("outer-small-member-size")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(destination, flags, 0o600)
    except OSError as exc:
        raise _fail("outer-member-destination") from exc
    # Archive members may be gigabytes; only retain the small manifest/checksum.
    raw = bytearray() if retain_bytes else None
    written = 0
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as output, archive.open(member, "r") as source:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > maximum or written > member.file_size:
                    raise _fail("outer-member-size")
                output.write(chunk)
                if raw is not None:
                    if len(raw) + len(chunk) > MAX_MANIFEST_BYTES:
                        raise _fail("outer-small-member-size")
                    raw.extend(chunk)
            output.flush()
            os.fsync(descriptor)
        if written != member.file_size:
            raise _fail("outer-member-truncated")
        os.fchmod(descriptor, 0o600)
    except (OSError, zipfile.BadZipFile, RuntimeError, zlib.error) as exc:
        raise _fail("outer-member-read") from exc
    finally:
        os.close(descriptor)
    return bytes(raw) if raw is not None else None


def fetch_reusable_archive(
    *,
    api: Api,
    repository: str,
    repository_root: Path,
    run_id: str,
    attempt: str,
    source_sha: str,
    output_dir: Path,
) -> dict[str, str]:
    if (
        repository != REPOSITORY
        or not repository_root.is_absolute()
        or release_reuse.RUN_ID.fullmatch(run_id) is None
        or release_reuse.RUN_ID.fullmatch(attempt) is None
        or release_reuse.SHA40.fullmatch(source_sha) is None
        or not output_dir.is_absolute()
    ):
        raise _fail("fetch-inputs")
    try:
        repository_metadata = repository_root.lstat()
        if (
            not stat.S_ISDIR(repository_metadata.st_mode)
            or stat.S_ISLNK(repository_metadata.st_mode)
            or repository_root.resolve(strict=True) != repository_root
        ):
            raise _fail("fetch-repository-root")
    except OSError as exc:
        raise _fail("fetch-repository-root") from exc
    output_parent = output_dir.parent
    try:
        parent_metadata = output_parent.lstat()
        if (
            not stat.S_ISDIR(parent_metadata.st_mode)
            or stat.S_ISLNK(parent_metadata.st_mode)
            or parent_metadata.st_uid != os.geteuid()
            or stat.S_IMODE(parent_metadata.st_mode) & 0o022
            or output_parent.resolve(strict=True) != output_parent
            or os.path.lexists(output_dir)
        ):
            raise _fail("fetch-output-parent")
        os.mkdir(output_dir, 0o700)
    except OSError as exc:
        raise _fail("fetch-output-parent") from exc
    try:
        if output_dir.lstat().st_uid != os.geteuid() or stat.S_IMODE(output_dir.lstat().st_mode) != 0o700:
            raise _fail("fetch-output-metadata")
        workflow = api.json(f"repos/{repository}/actions/workflows/platform-security.yml")
        run = api.json(f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}")
        if not isinstance(workflow, dict) or not isinstance(run, dict):
            raise _fail("security-run-shape")
        _validate_workflow_run(
            workflow, run, run_id=run_id, attempt=attempt, source_sha=source_sha
        )
        jobs = _all_pages(
            api,
            route=f"actions/runs/{run_id}/attempts/{attempt}/jobs",
            collection="jobs",
            max_rows=MAX_JOB_ROWS,
        )
        _validate_producer_job(jobs)

        artifact_name = f"{ARTIFACT_PREFIX}{run_id}-{attempt}"
        artifacts = _all_pages(
            api,
            route=f"actions/runs/{run_id}/artifacts",
            collection="artifacts",
            max_rows=MAX_ARTIFACT_ROWS,
        )
        matches = [row for row in artifacts if row.get("name") == artifact_name]
        if len(matches) != 1:
            raise _fail("reuse-artifact-ambiguous")
        listed = matches[0]
        artifact_id, listed_digest, listed_size = _validate_artifact_metadata(
            listed,
            artifact_name=artifact_name,
            run_id=run_id,
            attempt=attempt,
            source_sha=source_sha,
        )
        direct = api.json(f"repos/{repository}/actions/artifacts/{artifact_id}")
        if not isinstance(direct, dict) or not _same_artifact_identity(listed, direct):
            raise _fail("reuse-artifact-metadata-changed")
        direct_id, digest, size = _validate_artifact_metadata(
            direct,
            artifact_name=artifact_name,
            run_id=run_id,
            attempt=attempt,
            source_sha=source_sha,
        )
        if direct_id != artifact_id or digest != listed_digest or size != listed_size:
            raise _fail("reuse-artifact-metadata-mismatch")

        outer_zip = output_dir / "outer-artifact.zip"
        api.download(
            f"repos/{repository}/actions/artifacts/{artifact_id}/zip",
            outer_zip,
            maximum_bytes=MAX_OUTER_ZIP_BYTES,
        )
        digest_hasher = hashlib.sha256()
        with outer_zip.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest_hasher.update(chunk)
        metadata = outer_zip.lstat()
        if (
            digest_hasher.hexdigest() != digest.removeprefix("sha256:")
            or metadata.st_size != size
            or not stat.S_ISREG(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) != 0o600
        ):
            raise _fail("reuse-outer-digest")

        try:
            with zipfile.ZipFile(outer_zip, mode="r", allowZip64=True) as outer:
                infos = outer.infolist()
                if (
                    len(infos) != 3
                    or len({item.filename for item in infos}) != len(infos)
                    or any("/" in item.filename or "\\" in item.filename or item.filename in {"", ".", ".."} for item in infos)
                ):
                    raise _fail("reuse-outer-members")
                for item in infos:
                    member_limit = (
                        MAX_MANIFEST_BYTES if item.filename == "reuse-manifest.json"
                        else release_reuse.MAX_CHECKSUM_BYTES if item.filename.endswith(".sha256")
                        else release_reuse.artifact_validator.MAX_ARCHIVE_BYTES
                    )
                    mode = (item.external_attr >> 16) & 0xFFFF
                    kind = stat.S_IFMT(mode)
                    if (
                        item.is_dir()
                        or item.filename != Path(item.filename).name
                        or item.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                        or item.flag_bits & 0x1
                        or item.file_size < 0
                        or item.file_size > member_limit
                        or item.compress_size < 0
                        or kind not in (0, stat.S_IFREG)
                        or mode & 0o7000
                    ):
                        raise _fail("reuse-outer-member-metadata")
                manifest_info = next((item for item in infos if item.filename == "reuse-manifest.json"), None)
                if manifest_info is None or manifest_info.file_size > MAX_MANIFEST_BYTES:
                    raise _fail("reuse-outer-manifest")
                manifest_buffer = bytearray()
                with outer.open(manifest_info, "r") as source:
                    while chunk := source.read(65536):
                        if len(manifest_buffer) + len(chunk) > MAX_MANIFEST_BYTES:
                            raise _fail("reuse-outer-manifest-size")
                        manifest_buffer.extend(chunk)
                manifest = _decode_json(bytes(manifest_buffer), label="reuse-manifest", maximum=MAX_MANIFEST_BYTES)
                if not isinstance(manifest, dict):
                    raise _fail("reuse-manifest-shape")
                source_slug = manifest.get("source_release_slug")
                if not isinstance(source_slug, str) or release_reuse.SOURCE_SLUG.fullmatch(source_slug) is None:
                    raise _fail("reuse-source-slug")
                archive_name = f"{source_slug}.tar.gz"
                checksum_name = f"{archive_name}.sha256"
                expected_names = {archive_name, checksum_name, "reuse-manifest.json"}
                if {item.filename for item in infos} != expected_names:
                    raise _fail("reuse-outer-members")
                by_name = {item.filename: item for item in infos}
                archive_path = output_dir / archive_name
                checksum_path = output_dir / checksum_name
                manifest_path = output_dir / "reuse-manifest.json"
                checksum_raw = _write_zip_member(
                    outer, by_name[checksum_name], checksum_path, maximum=release_reuse.MAX_CHECKSUM_BYTES
                )
                manifest_raw = _write_zip_member(
                    outer, by_name["reuse-manifest.json"], manifest_path, maximum=MAX_MANIFEST_BYTES
                )
                _write_zip_member(
                    outer, by_name[archive_name], archive_path,
                    maximum=release_reuse.artifact_validator.MAX_ARCHIVE_BYTES,
                )
        except ReuseFetchError:
            raise
        except (
            OSError,
            EOFError,
            RuntimeError,
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            zlib.error,
        ) as exc:
            raise _fail("reuse-outer-zip") from exc
        if checksum_raw is None or manifest_raw is None:
            raise _fail("reuse-outer-small-members")
        validated_slug = _validate_manifest_binding(
            manifest_raw,
            repository=repository,
            run_id=run_id,
            attempt=attempt,
            source_sha=source_sha,
            archive_name=archive_name,
            checksum_raw=checksum_raw,
        )
        archive_sha, archive_size = release_reuse._hash_regular(
            archive_path, maximum_bytes=release_reuse.artifact_validator.MAX_ARCHIVE_BYTES
        )
        if archive_sha != manifest["source_archive_sha256"] or archive_size <= 0:
            raise _fail("reuse-inner-archive-digest")
        try:
            expected_manifest = release_reuse.create_manifest(
                repository_root=repository_root,
                artifact=archive_path,
                checksum=checksum_path,
                release_slug=validated_slug,
                repository=repository,
                source_sha=source_sha,
                security_run_id=run_id,
                security_run_attempt=attempt,
                compression="true",
                python_contract="3.12 linux x86_64",
            )
        except (
            release_reuse.ReuseError,
            release_reuse.artifact_validator.ArtifactError,
            OSError,
            tarfile.TarError,
            RecursionError,
            ValueError,
        ) as exc:
            reason = release_reuse.diagnostic_reason(exc)
            diagnostic = (
                f"inner-content-{reason}"
                if f"inner-content-{reason}" in FETCH_DIAGNOSTIC_REASONS
                else "inner-content-validation"
            )
            raise _fail(diagnostic) from exc
        if expected_manifest != manifest:
            raise _fail("inner-manifest-content-mismatch")
        checksum_sha = hashlib.sha256(checksum_raw).hexdigest()
        manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
        outer_zip.unlink()
        identity = {
            "schema": 1,
            "artifact_id": artifact_id,
            "artifact_digest": digest,
            "artifact_size": str(size),
            "source_sha": source_sha,
            "security_run_id": run_id,
            "security_run_attempt": attempt,
            "source_release_slug": validated_slug,
            "source_archive_sha256": archive_sha,
            "source_checksum_sha256": checksum_sha,
            "source_reuse_manifest_sha256": manifest_sha,
        }
        identity_path = output_dir / "source-artifact-identity.json"
        raw_identity = (json.dumps(identity, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        descriptor = os.open(
            identity_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            view = memoryview(raw_identity)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise _fail("reuse-identity-write")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return {
            "artifact_id": artifact_id,
            "artifact_digest": digest,
            "source_release_slug": validated_slug,
            "source_archive_sha256": archive_sha,
            "source_checksum_sha256": checksum_sha,
            "source_reuse_manifest_sha256": manifest_sha,
            "archive_path": str(archive_path),
            "checksum_path": str(checksum_path),
            "manifest_path": str(manifest_path),
            "identity_path": str(identity_path),
        }
    except BaseException:
        if output_dir.exists() and output_dir.is_dir() and not output_dir.is_symlink():
            shutil.rmtree(output_dir)
        raise


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    fetch = parser.add_subparsers(dest="command", required=True).add_parser("fetch")
    fetch.add_argument("--repository", required=True)
    fetch.add_argument("--repository-root", type=Path, required=True)
    fetch.add_argument("--run-id", required=True)
    fetch.add_argument("--run-attempt", required=True)
    fetch.add_argument("--source-sha", required=True)
    fetch.add_argument("--output-dir", type=Path, required=True)
    fetch.add_argument("--github-output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = fetch_reusable_archive(
            api=GhApi(args.repository),
            repository=args.repository,
            repository_root=args.repository_root,
            run_id=args.run_id,
            attempt=args.run_attempt,
            source_sha=args.source_sha,
            output_dir=args.output_dir,
        )
        output = args.github_output
        with output.open("a", encoding="utf-8") as stream:
            for key, value in result.items():
                if "\n" in value or "\r" in value:
                    raise _fail("output-value")
                stream.write(f"{key}={value}\n")
        print(
            "RELEASE_REUSE_SOURCE schema=1 status=passed "
            f"artifact_id={result['artifact_id']} artifact_digest={result['artifact_digest']}"
        )
        return 0
    except (
        ReuseFetchError,
        OSError,
        zlib.error,
        workflow_provenance.ProvenanceError,
        release_reuse.ReuseError,
        zipfile.BadZipFile,
        ValueError,
    ) as exc:
        print(
            "RELEASE_REUSE_SOURCE schema=1 status=failed "
            f"reason={_diagnostic_reason(exc)}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
