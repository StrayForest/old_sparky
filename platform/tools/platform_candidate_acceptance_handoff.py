#!/usr/bin/env python3
"""Verify and materialize the exact sealed E/P candidate acceptance handoff."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import time
import zipfile


MAX_RELEASE_ARCHIVE_BYTES = 2_000_000_000
MAX_ORIGIN_DESCRIPTOR_BYTES = 32 * 1024
MAX_BUNDLE_ZIP_OVERHEAD_BYTES = 64 * 1024
MAX_BUNDLE_INPUT_BYTES = 2 * MAX_RELEASE_ARCHIVE_BYTES + MAX_ORIGIN_DESCRIPTOR_BYTES
MAX_ARTIFACT_BYTES = MAX_BUNDLE_INPUT_BYTES + MAX_BUNDLE_ZIP_OVERHEAD_BYTES
MAX_METADATA_BYTES = 256 * 1024
MAX_RELEASE_JSON_BYTES = 65_536
SEALER_JOB = "Verify and seal exact target and baseline archives"
SECURITY_JOB = "Validate exact security provenance"
DEPLOY_BUILD_JOB = "Build deploy-only immutable release artifact in CI"
OTHER_BUILD_JOB = "Build immutable release artifact in CI"
SEALER_WAIT_SECONDS = 140 * 60  # Build (45), provenance (15), seal (75), scheduling (5).
SEALER_STEPS = {
    "Sealed handoff": re.compile(
        r"(?P<handoff_artifact_id>[1-9][0-9]{0,31}) "
        r"(?P<handoff_artifact_digest>(?:sha256:)?[0-9a-f]{64})"
    ),
    "Sealed candidate": re.compile(
        r"(?P<candidate_artifact_id>[1-9][0-9]{0,31}) "
        r"(?P<candidate_artifact_digest>sha256:[0-9a-f]{64})"
    ),
    "Sealed origins": re.compile(r"(?P<origins_sha256>[0-9a-f]{64})"),
    "Sealed security": re.compile(r"(?P<security_digest>[0-9a-f]{64})"),
}
ORIGIN_FIELDS = {
    "source_sha",
    "release_slug",
    "artifact_sha256",
    "release_json_sha256",
    "outer_artifact_id",
    "outer_artifact_digest",
    "run_id",
    "run_attempt",
}
ORIGIN_KEYS = {"schema_version", "baseline", "candidate"}


class HandoffError(ValueError):
    """The supplied handoff does not match the exact sealed contract."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise HandoffError("duplicate JSON object key")
        result[key] = value
    return result


def _load_json(path: Path, label: str) -> object:
    try:
        raw = path.read_bytes()
        if len(raw) > MAX_METADATA_BYTES:
            raise HandoffError(f"{label} exceeds its bounded size")
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError, HandoffError):
        raise HandoffError(f"{label} is unavailable or malformed") from None


def _is_sha(value: object, size: int = 64) -> bool:
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{size}}}", value) is not None


def _positive_decimal(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,31}", value) is not None


def _required_input(
    value: object,
    *,
    field: str,
    valid: Callable[[str], bool],
) -> str:
    if value is None or value == "":
        raise HandoffError(f"{field}_missing")
    if not isinstance(value, str) or not valid(value):
        raise HandoffError(f"{field}_malformed")
    return value


def _is_raw_or_prefixed_sha256(value: str) -> bool:
    return _is_sha(value.removeprefix("sha256:"))


def _sealer_outputs(
    payload: object, *, run_id: str, attempt: str, target_sha: str, mode: str
) -> dict[str, str] | None:
    """Return only successful, output-bound steps from this attempt's unique sealer."""
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if (
        not isinstance(jobs, list)
        or type(payload.get("total_count")) is not int
        or payload["total_count"] != len(jobs)
        or not 1 <= len(jobs) <= 100
    ):
        raise HandoffError("attempt job inventory is incomplete")
    seen: set[int] = set()
    build = DEPLOY_BUILD_JOB if mode == "deploy" else OTHER_BUILD_JOB
    required = (build, SECURITY_JOB, SEALER_JOB)
    evidence = {}
    for job in jobs:
        if (
            not isinstance(job, dict)
            or type(job.get("id")) is not int
            or job["id"] <= 0
            or job["id"] in seen
            or not isinstance(job.get("name"), str)
        ):
            raise HandoffError("attempt job identity is invalid")
        seen.add(job["id"])
        name = job["name"]
        if not name.startswith(required):
            continue
        if name not in required or name in evidence:
            raise HandoffError("required job is ambiguous")
        if (
            type(job.get("run_id")) is not int or job["run_id"] != int(run_id)
            or type(job.get("run_attempt")) is not int or job["run_attempt"] != int(attempt)
            or job.get("head_sha") != target_sha
        ):
            raise HandoffError("required job belongs to a different workflow attempt")
        evidence[name] = job
        if (
            job.get("status") in ("queued", "waiting", "pending", "in_progress", "requested")
            and job.get("conclusion") is None
        ):
            continue
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            raise HandoffError("build, provenance or sealing did not succeed")
    if any(name not in evidence or evidence[name]["status"] != "completed" for name in required):
        return None
    steps = evidence[SEALER_JOB].get("steps")
    if not isinstance(steps, list) or not all(
        isinstance(step, dict) and isinstance(step.get("name"), str) for step in steps
    ):
        raise HandoffError("sealer steps are unavailable")
    outputs: dict[str, str] = {}
    for prefix, pattern in SEALER_STEPS.items():
        matches = [step for step in steps if step["name"].startswith(prefix)]
        if (
            len(matches) != 1
            or matches[0].get("status") != "completed"
            or matches[0].get("conclusion") != "success"
            or not matches[0]["name"].startswith(prefix + " ")
        ):
            raise HandoffError("sealer output step is missing, failed or ambiguous")
        match = pattern.fullmatch(matches[0]["name"][len(prefix) + 1:])
        if match is None:
            raise HandoffError("sealer output is malformed")
        outputs.update(match.groupdict())
    return outputs


def wait(args: argparse.Namespace) -> None:
    if not (_positive_decimal(args.run_id) and _positive_decimal(args.attempt)
            and _is_sha(args.target_sha, 40)):
        raise HandoffError("invalid workflow attempt identity")
    endpoint = (
        f"repos/StrayForest/old_sparky/actions/runs/{args.run_id}/attempts/"
        f"{args.attempt}/jobs?per_page=100"
    )
    started = time.monotonic()
    deadline = started + SEALER_WAIT_SECONDS
    transient_errors = 0
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            response = subprocess.run(
                ["gh", "api", "--method", "GET", endpoint],
                capture_output=True, check=True, timeout=min(20, remaining),
            )
            payload = json.loads(response.stdout, object_pairs_hook=_unique_object)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            if isinstance(exc, subprocess.CalledProcessError) and not re.search(
                rb"\(HTTP 50[234]\)\s*$", exc.stderr or b""
            ):
                raise HandoffError("attempt job request failed") from None
            transient_errors += 1
            if transient_errors > 2:
                raise HandoffError("attempt job request retry limit exceeded") from None
            time.sleep(min(5, max(0, deadline - time.monotonic())))
            continue
        except (OSError, ValueError):
            raise HandoffError("attempt job inventory unavailable") from None
        outputs = _sealer_outputs(
            payload, run_id=args.run_id, attempt=args.attempt,
            target_sha=args.target_sha, mode=args.mode,
        )
        now = time.monotonic()
        if now >= deadline:
            break
        if outputs is not None:
            _write_outputs(Path(args.github_output), outputs)
            return
        time.sleep(min(10 if now - started < 300 else 30, deadline - now))
    raise HandoffError("timed out waiting for the exact sealer")


def _validate_bundle_size_budget(
    baseline_bytes: int,
    candidate_bytes: int,
    origins_bytes: int,
    artifact_bytes: int,
) -> None:
    sizes = (baseline_bytes, candidate_bytes, origins_bytes, artifact_bytes)
    if any(type(size) is not int or size < 0 for size in sizes):
        raise HandoffError("sealed E/P size budget fields are malformed")
    if (
        baseline_bytes > MAX_RELEASE_ARCHIVE_BYTES
        or candidate_bytes > MAX_RELEASE_ARCHIVE_BYTES
        or origins_bytes > MAX_ORIGIN_DESCRIPTOR_BYTES
        or baseline_bytes + candidate_bytes + origins_bytes > MAX_BUNDLE_INPUT_BYTES
        or artifact_bytes > MAX_ARTIFACT_BYTES
        or artifact_bytes - (baseline_bytes + candidate_bytes + origins_bytes)
        > MAX_BUNDLE_ZIP_OVERHEAD_BYTES
    ):
        raise HandoffError("sealed E/P bundle exceeds its closed size budget")


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_metadata(
    metadata: object,
    *,
    artifact_id: str,
    artifact_digest: str,
    artifact_name: str,
    run_id: str,
    attempt: str,
    source_sha: str,
    zip_path: Path,
) -> None:
    if not isinstance(metadata, dict):
        raise HandoffError("sealed artifact metadata has the wrong shape")
    expected_digest = f"sha256:{artifact_digest}"
    size = metadata.get("size_in_bytes")
    linked = metadata.get("workflow_run")
    if (
        type(metadata.get("id")) is not int
        or metadata.get("id") != int(artifact_id)
        or metadata.get("name") != artifact_name
        or metadata.get("expired") is not False
        or metadata.get("digest") != expected_digest
        or type(size) is not int
        or not 1 <= size <= MAX_ARTIFACT_BYTES
        or not isinstance(linked, dict)
        or type(linked.get("id")) is not int
        or linked.get("id") != int(run_id)
        or linked.get("head_sha") != source_sha
        or linked.get("head_branch") != "dev"
        or (
            linked.get("run_attempt") is not None
            and (
                type(linked.get("run_attempt")) is not int
                or linked.get("run_attempt") != int(attempt)
            )
        )
    ):
        raise HandoffError("sealed artifact metadata does not match this workflow attempt")
    try:
        actual_size = zip_path.stat().st_size
    except OSError:
        raise HandoffError("sealed artifact ZIP is unavailable") from None
    if actual_size != size or _hash_file(zip_path) != artifact_digest:
        raise HandoffError("sealed artifact ZIP differs from its authenticated metadata")


def _validate_origin_row(row: object, role: str) -> dict[str, str]:
    if not isinstance(row, dict) or set(row) != ORIGIN_FIELDS:
        raise HandoffError(f"{role} archive origin is not closed")
    values = {key: row.get(key) for key in ORIGIN_FIELDS}
    if (
        not _is_sha(values["source_sha"], 40)
        or not isinstance(values["release_slug"], str)
        or not _is_sha(values["artifact_sha256"])
        or not _is_sha(values["release_json_sha256"])
        or not _positive_decimal(values["outer_artifact_id"])
        or not isinstance(values["outer_artifact_digest"], str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", values["outer_artifact_digest"]) is None
        or not _positive_decimal(values["run_id"])
        or not _positive_decimal(values["run_attempt"])
    ):
        raise HandoffError(f"{role} archive origin fields are malformed")
    slug = values["release_slug"]
    match = re.fullmatch(r"gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})", slug)
    if (
        match is None
        or match.group(1) != values["run_id"]
        or match.group(2) != values["run_attempt"]
        or match.group(3) != values["source_sha"][:12]
    ):
        raise HandoffError(f"{role} archive slug does not bind its exact source run")
    return {key: str(value) for key, value in values.items()}


def _validate_release_manifest(archive_path: Path, origin: dict[str, str]) -> None:
    expected_path = f"{origin['release_slug']}/RELEASE.json"
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            matches = [item for item in archive.getmembers() if item.name == expected_path]
            if len(matches) != 1:
                raise HandoffError("release archive manifest is missing or ambiguous")
            item = matches[0]
            if not item.isfile() or item.size > MAX_RELEASE_JSON_BYTES:
                raise HandoffError("release archive manifest is unsafe")
            member = archive.extractfile(item)
            if member is None:
                raise HandoffError("release archive manifest cannot be read")
            raw = member.read(MAX_RELEASE_JSON_BYTES + 1)
    except (OSError, tarfile.TarError, EOFError):
        raise HandoffError("release archive is malformed") from None
    if (
        len(raw) > MAX_RELEASE_JSON_BYTES
        or hashlib.sha256(raw).hexdigest() != origin["release_json_sha256"]
    ):
        raise HandoffError("release archive manifest digest differs from its origin")
    try:
        release = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, HandoffError):
        raise HandoffError("release archive manifest is malformed") from None
    if (
        not isinstance(release, dict)
        or release.get("source_git_commit") != origin["source_sha"]
        or release.get("release_slug") != origin["release_slug"]
    ):
        raise HandoffError("release archive manifest identity differs from its origin")


def _validate_origins(raw: bytes, expected_sha256: str, target_sha: str) -> dict[str, dict[str, str]]:
    if not _is_sha(expected_sha256) or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise HandoffError("sealed archive origins differ from the trusted sealer output")
    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, HandoffError):
        raise HandoffError("sealed archive origins are malformed") from None
    try:
        canonical = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    except (TypeError, UnicodeError, ValueError):
        raise HandoffError("sealed archive origins are not canonical JSON") from None
    if (
        raw != canonical
        or not isinstance(value, dict)
        or set(value) != ORIGIN_KEYS
        or type(value.get("schema_version")) is not int
        or value.get("schema_version") != 1
    ):
        raise HandoffError("sealed archive origins differ from the trusted sealer output")
    baseline = _validate_origin_row(value.get("baseline"), "baseline")
    candidate = _validate_origin_row(value.get("candidate"), "candidate")
    if candidate["source_sha"] != target_sha:
        raise HandoffError("candidate archive does not bind the exact target source")
    return {"baseline": baseline, "candidate": candidate}


def _extract_bundle(
    zip_path: Path,
    destination: Path,
    expected_origins_sha256: str,
    target_sha: str,
) -> tuple[dict[str, dict[str, str]], Path]:
    try:
        destination.mkdir(mode=0o700)
        destination_info = destination.lstat()
    except OSError:
        raise HandoffError("sealed artifact destination is not fresh") from None
    if (
        not stat.S_ISDIR(destination_info.st_mode)
        or stat.S_ISLNK(destination_info.st_mode)
        or destination_info.st_uid != os.geteuid()
        or stat.S_IMODE(destination_info.st_mode) != 0o700
    ):
        raise HandoffError("sealed artifact destination permissions are invalid")
    try:
        with zipfile.ZipFile(zip_path, allowZip64=False) as bundle:
            infos = bundle.infolist()
            if len(infos) != 3 or len({item.filename for item in infos}) != 3:
                raise HandoffError("sealed artifact member set is not closed")
            origins_info = next((item for item in infos if item.filename == "origins.json"), None)
            if origins_info is None or origins_info.file_size > MAX_ORIGIN_DESCRIPTOR_BYTES:
                raise HandoffError("sealed artifact origin descriptor is missing or oversized")
            origins_raw = bundle.read(origins_info)
            origins = _validate_origins(origins_raw, expected_origins_sha256, target_sha)
            expected_members = {
                "origins.json",
                f"{origins['baseline']['release_slug']}.tar.gz",
                f"{origins['candidate']['release_slug']}.tar.gz",
            }
            if {item.filename for item in infos} != expected_members:
                raise HandoffError("sealed artifact contains unexpected archive members")
            archive_sizes = {
                item.filename: item.file_size for item in infos if item.filename != "origins.json"
            }
            archive_sizes_values = tuple(archive_sizes.values())
            if len(archive_sizes_values) != 2:
                raise HandoffError("sealed artifact archive member count is invalid")
            _validate_bundle_size_budget(
                archive_sizes[f"{origins['baseline']['release_slug']}.tar.gz"],
                archive_sizes[f"{origins['candidate']['release_slug']}.tar.gz"],
                origins_info.file_size,
                zip_path.stat().st_size,
            )
            for item in infos:
                kind = (item.external_attr >> 16) & 0o170000
                if (
                    item.is_dir()
                    or kind not in (0, stat.S_IFREG)
                    or item.file_size
                    > (
                        MAX_ORIGIN_DESCRIPTOR_BYTES
                        if item.filename == "origins.json"
                        else MAX_RELEASE_ARCHIVE_BYTES
                    )
                    or item.flag_bits & 0x1
                    or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                ):
                    raise HandoffError("sealed artifact contains an unsafe member")
                target = destination / item.filename
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(target, flags, 0o600)
                copied = 0
                with os.fdopen(descriptor, "wb") as output, bundle.open(item) as source:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        copied += len(chunk)
                        if copied > item.file_size or copied > MAX_ARTIFACT_BYTES:
                            raise HandoffError("sealed artifact member exceeds its declared size")
                        output.write(chunk)
                if copied != item.file_size:
                    raise HandoffError("sealed artifact member is truncated")
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError):
        raise HandoffError("sealed artifact ZIP is malformed") from None
    for role, origin in origins.items():
        archive_path = destination / f"{origin['release_slug']}.tar.gz"
        if _hash_file(archive_path) != origin["artifact_sha256"]:
            raise HandoffError(f"{role} release archive differs from its sealed origin")
        _validate_release_manifest(archive_path, origin)
    return origins, destination


def verify(args: argparse.Namespace) -> None:
    artifact_id = _required_input(
        getattr(args, "artifact_id", None),
        field="artifact_id",
        valid=_positive_decimal,
    )
    artifact_digest_input = _required_input(
        getattr(args, "artifact_digest", None),
        field="artifact_digest",
        valid=_is_raw_or_prefixed_sha256,
    )
    artifact_digest = artifact_digest_input.removeprefix("sha256:")
    run_id = _required_input(
        getattr(args, "run_id", None), field="run_id", valid=_positive_decimal
    )
    attempt = _required_input(
        getattr(args, "attempt", None), field="attempt", valid=_positive_decimal
    )
    target_sha = _required_input(
        getattr(args, "target_sha", None),
        field="target_sha",
        valid=lambda value: _is_sha(value, 40),
    )
    candidate_artifact_id = _required_input(
        getattr(args, "candidate_artifact_id", None),
        field="candidate_artifact_id",
        valid=_positive_decimal,
    )
    candidate_artifact_digest = _required_input(
        getattr(args, "candidate_artifact_digest", None),
        field="candidate_artifact_digest",
        valid=lambda value: re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None,
    )
    expected_name = f"platform-candidate-acceptance-inputs-{run_id}-{attempt}"
    metadata = _load_json(Path(args.metadata), "sealed artifact metadata")
    _validate_metadata(
        metadata,
        artifact_id=artifact_id,
        artifact_digest=artifact_digest,
        artifact_name=expected_name,
        run_id=run_id,
        attempt=attempt,
        source_sha=target_sha,
        zip_path=Path(args.zip),
    )
    origins, destination = _extract_bundle(
        Path(args.zip), Path(args.destination), args.expected_origins_sha256, target_sha
    )
    candidate = origins["candidate"]
    if (
        candidate["outer_artifact_id"] != candidate_artifact_id
        or candidate["outer_artifact_digest"] != candidate_artifact_digest
        or candidate["run_id"] != run_id
        or candidate["run_attempt"] != attempt
        or candidate["release_slug"] != f"gha-{run_id}-{attempt}-{target_sha[:12]}"
    ):
        raise HandoffError("candidate origin differs from the exact production build output")
    output_values = {
        "origins_json": json.dumps(
            {"schema_version": 1, **origins}, sort_keys=True, separators=(",", ":")
        ),
    }
    for role, prefix in (("baseline", "baseline"), ("candidate", "candidate")):
        origin = origins[role]
        output_values.update(
            {
                f"{prefix}_archive_path": str(destination / f"{origin['release_slug']}.tar.gz"),
                f"{prefix}_archive_sha256": origin["artifact_sha256"],
                f"{prefix}_release_slug": origin["release_slug"],
                f"{prefix}_outer_artifact_id": origin["outer_artifact_id"],
                f"{prefix}_outer_artifact_digest": origin["outer_artifact_digest"],
                f"{prefix}_run_id": origin["run_id"],
                f"{prefix}_run_attempt": origin["run_attempt"],
                f"{prefix}_source_sha": origin["source_sha"],
            }
        )
    _write_outputs(Path(args.github_output), output_values)


def _write_outputs(output: Path, output_values: dict[str, str]) -> None:
    try:
        with output.open("a", encoding="utf-8") as stream:
            for key, value in output_values.items():
                stream.write(f"{key}={value}\n")
    except OSError:
        raise HandoffError("handoff outputs could not be recorded") from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    wait_parser = subparsers.add_parser("wait")
    wait_parser.add_argument("--mode", required=True, choices=("deploy", "baseline-reconcile", "recovery-deploy"))
    verify_parser = subparsers.add_parser("verify")
    for command in (wait_parser, verify_parser):
        for name in ("github-output", "run-id", "attempt", "target-sha"):
            command.add_argument(f"--{name}", required=True)
    for name in (
        "artifact-id",
        "artifact-digest",
        "metadata",
        "zip",
        "destination",
        "candidate-artifact-id",
        "candidate-artifact-digest",
        "expected-origins-sha256",
    ):
        verify_parser.add_argument(f"--{name}", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "wait":
            wait(args)
        else:
            verify(args)
    except HandoffError as exc:
        print(f"Candidate acceptance handoff rejected: {exc}.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
