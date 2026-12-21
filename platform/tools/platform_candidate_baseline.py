#!/usr/bin/env python3
"""Prove a candidate archive is migration-compatible with its active baseline.

The caller must obtain both archives and their outer artifact metadata through
the authenticated GitHub Actions artifact path. This helper binds those
metadata to the exact inner bytes, release manifest, source identity, and
static Alembic inventory; it never downloads or substitutes artifacts.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tarfile
from typing import Any


SHA_RE = re.compile(r"^[a-f0-9]{40}$")
HEX_RE = re.compile(r"^[a-f0-9]{64}$")
RUN_RE = re.compile(r"^[1-9][0-9]{0,31}$")
SLUG_RE = re.compile(r"^gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([a-f0-9]{12})$")
MAX_ARCHIVE_BYTES = 2_000_000_000
MAX_MEMBERS = 200_000
MAX_REVISION_BYTES = 2_000_000
MAX_RELEASE_JSON_BYTES = 65_536
MAX_PROOF_BYTES = 65_536

REQUIRED_JOURNEYS = [
    "candidate:artifact-identity@desktop-chromium",
    "candidate:anonymous-public-routes@desktop-chromium",
    "candidate:public-content-rendering@desktop-chromium",
    "candidate:artifact-identity@pixel-5-chromium",
    "candidate:anonymous-public-routes@pixel-5-chromium",
    "candidate:public-content-rendering@pixel-5-chromium",
    "candidate:artifact-identity@iphone-13-webkit",
    "candidate:anonymous-public-routes@iphone-13-webkit",
    "candidate:public-content-rendering@iphone-13-webkit",
    "candidate:user-workflow@desktop-chromium",
]
RUNTIME_PROOF_KEYS = frozenset({
    "schema_version", "kind", "status", "workflow_run_id", "workflow_run_attempt",
    "job_id", "database_name", "database_schema", "database_oid",
    "postgres_service_id_sha256", "database_binding_sha256",
    "baseline_acceptance_receipt_sha256", "baseline_source_sha", "baseline_archive_sha256",
    "baseline_head", "pre_migration_head", "candidate_source_sha", "candidate_archive_sha256",
    "candidate_head", "post_migration_head", "candidate_migration_receipt_sha256",
    "post_migration_acceptance_receipt_sha256", "journey_report_sha256",
    "cleanup_receipt_sha256", "journeys", "test_counts",
})
BASELINE_GATE_RECEIPT_KEYS_V2 = frozenset({
    "schema_version", "kind", "status", "source_sha", "release_slug", "artifact_sha256",
    "outer_artifact_id", "outer_artifact_digest", "workflow_run_id", "workflow_run_attempt",
    "classifier_run_id", "classifier_run_attempt", "security_provenance_digest",
    "baseline_runtime_proof_digest", "public_source_id", "public_fixture_manifest_sha256",
    "journey_report_sha256", "cleanup_receipt_sha256", "journeys", "test_counts", "checks",
    "database_binding_sha256", "database_oid",
})
BASELINE_GATE_CHECKS = frozenset({
    "artifact_identity", "isolated_database_migration", "candidate_api_and_web",
    "canonical_tls_and_sni", "candidate_static_assets", "public_patch_source",
    "public_icon_reachability", "authenticated_user_journeys", "fixture_cleanup",
})


class BaselineError(RuntimeError):
    pass


def _sha_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _exact_int(value: Any, label: str) -> int:
    if type(value) is not int:
        raise BaselineError(f"{label} is invalid")
    return value


def _decode_scalar(node: ast.expr | None, label: str) -> str | None:
    if node is None or isinstance(node, ast.Constant) and node.value is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value:
        return node.value
    raise BaselineError(f"Alembic {label} declaration is not static")


def _decode_down_revision(node: ast.expr | None) -> tuple[str, ...]:
    if node is None or isinstance(node, ast.Constant) and node.value is None:
        return ()
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value:
        return (node.value,)
    if isinstance(node, (ast.Tuple, ast.List)):
        values = tuple(_decode_scalar(item, "down_revision") for item in node.elts)
        if any(value is None for value in values) or len(set(values)) != len(values):
            raise BaselineError("Alembic down_revision declaration is invalid")
        return tuple(value for value in values if value is not None)
    raise BaselineError("Alembic down_revision declaration is not static")


def _decode_revision_metadata(node: ast.expr | None, label: str) -> tuple[str, ...]:
    if node is None or isinstance(node, ast.Constant) and node.value is None:
        return ()
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value:
        return (node.value,)
    if isinstance(node, (ast.Tuple, ast.List)):
        values = tuple(_decode_scalar(item, label) for item in node.elts)
        if any(value is None for value in values) or len(set(values)) != len(values):
            raise BaselineError(f"Alembic {label} declaration is invalid")
        return tuple(value for value in values if value is not None)
    raise BaselineError(f"Alembic {label} declaration is not static")


def _revision_record(data: bytes, path: str) -> tuple[dict[str, Any], dict[str, tuple[str, ...]]]:
    if len(data) > MAX_REVISION_BYTES:
        raise BaselineError("Alembic revision file exceeds the size limit")
    try:
        tree = ast.parse(data.decode("utf-8"), filename=path)
    except (UnicodeError, SyntaxError) as exc:
        raise BaselineError("Alembic revision file is not valid static Python") from exc
    declarations: dict[str, ast.expr | None] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            for name in names:
                if name in {"revision", "down_revision", "branch_labels", "depends_on"}:
                    if name in declarations:
                        raise BaselineError("Alembic revision declaration is duplicated")
                    declarations[name] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
            if name in {"revision", "down_revision", "branch_labels", "depends_on"}:
                if name in declarations:
                    raise BaselineError("Alembic revision declaration is duplicated")
                declarations[name] = node.value
    if "revision" not in declarations:
        raise BaselineError("Alembic revision identifier is missing")
    revision = _decode_scalar(declarations["revision"], "revision")
    down_revision = _decode_down_revision(declarations.get("down_revision"))
    branch_labels = _decode_revision_metadata(declarations.get("branch_labels"), "branch_labels")
    depends_on = _decode_revision_metadata(declarations.get("depends_on"), "depends_on")
    if revision is None:
        raise BaselineError("Alembic revision identifier is invalid")
    return (
        {"revision": revision, "down_revision": list(down_revision), "path": path,
         "sha256": _sha_bytes(data)},
        {"branch_labels": branch_labels, "depends_on": depends_on},
    )


def _archive_identity(
    *, archive_path: Path, expected_sha256: str, source_sha: str, release_slug: str,
    outer_artifact_id: str, outer_artifact_digest: str, run_id: str, run_attempt: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, dict[str, tuple[str, ...]]]]:
    if not archive_path.is_absolute() or archive_path.is_symlink():
        raise BaselineError("release archive path is unsafe")
    if (not HEX_RE.fullmatch(expected_sha256) or not SHA_RE.fullmatch(source_sha)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", outer_artifact_digest)
            or not RUN_RE.fullmatch(outer_artifact_id) or not RUN_RE.fullmatch(run_id)
            or not RUN_RE.fullmatch(run_attempt)):
        raise BaselineError("release provenance metadata is malformed")
    slug = SLUG_RE.fullmatch(release_slug)
    if (slug is None or slug.group(1) != run_id or slug.group(2) != run_attempt
            or slug.group(3) != source_sha[:12]):
        raise BaselineError("release slug is not bound to artifact run and source")
    try:
        metadata = archive_path.stat()
    except OSError as exc:
        raise BaselineError("release archive is unavailable") from exc
    if not archive_path.is_file() or metadata.st_size <= 0 or metadata.st_size > MAX_ARCHIVE_BYTES:
        raise BaselineError("release archive size or type is invalid")
    if _sha_file(archive_path) != expected_sha256:
        raise BaselineError("release archive digest differs from authenticated metadata")

    expected_root = f"{release_slug}/"
    release_json: bytes | None = None
    revisions: list[dict[str, Any]] = []
    revision_metadata: dict[str, dict[str, tuple[str, ...]]] = {}
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            members = archive.getmembers()
            if len(members) > MAX_MEMBERS:
                raise BaselineError("release archive has too many members")
            seen: set[str] = set()
            for member in members:
                name = member.name
                path = PurePosixPath(name)
                if (path.is_absolute() or ".." in path.parts or "\\" in name
                        or not (name == release_slug or name.startswith(expected_root))
                        or name in seen or not (member.isfile() or member.isdir())):
                    raise BaselineError("release archive member path or type is invalid")
                seen.add(name)
                if member.issym() or member.islnk() or member.isdev():
                    raise BaselineError("release archive contains an unsupported member")
                relative = name[len(expected_root):] if name.startswith(expected_root) else ""
                if member.isfile() and relative == "RELEASE.json":
                    if member.size > MAX_RELEASE_JSON_BYTES:
                        raise BaselineError("RELEASE.json exceeds the size limit")
                    stream = archive.extractfile(member)
                    release_json = stream.read(MAX_RELEASE_JSON_BYTES + 1) if stream else None
                if (member.isfile() and relative.startswith("alembic/versions/")
                        and relative.endswith(".py") and "/" not in relative[len("alembic/versions/"):]):
                    if member.size > MAX_REVISION_BYTES:
                        raise BaselineError("Alembic revision file exceeds the size limit")
                    stream = archive.extractfile(member)
                    content = stream.read(MAX_REVISION_BYTES + 1) if stream else None
                    if content is None:
                        raise BaselineError("Alembic revision file is unavailable")
                    record, metadata_record = _revision_record(content, relative)
                    revisions.append(record)
                    revision_metadata[record["revision"]] = metadata_record
    except (OSError, tarfile.TarError) as exc:
        raise BaselineError("release archive cannot be read") from exc
    if release_json is None:
        raise BaselineError("release archive has no exact RELEASE.json")
    try:
        manifest = json.loads(release_json.decode("ascii"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError, BaselineError) as exc:
        raise BaselineError("release manifest is invalid") from exc
    if (not isinstance(manifest, dict) or manifest.get("source_git_commit") != source_sha
            or manifest.get("release_slug") != release_slug):
        raise BaselineError("release manifest identity differs from authenticated provenance")
    revisions.sort(key=lambda record: record["revision"])
    revisions_id = {record["revision"]: record for record in revisions}
    if not revisions or len(revisions_id) != len(revisions):
        raise BaselineError("Alembic revision inventory is missing or duplicated")
    referenced: set[str] = set()
    for record in revisions:
        for parent in record["down_revision"]:
            if parent not in revisions_id:
                raise BaselineError("Alembic inventory has an unresolved parent revision")
            referenced.add(parent)
    heads = sorted(set(revisions_id) - referenced)
    if len(heads) != 1:
        raise BaselineError("Alembic inventory does not have exactly one head")
    reachable: set[str] = set()
    visiting: set[str] = set()

    def visit(revision: str) -> None:
        if revision in visiting:
            raise BaselineError("Alembic inventory contains a revision cycle")
        if revision in reachable:
            return
        visiting.add(revision)
        for parent in revisions_id[revision]["down_revision"]:
            visit(parent)
        visiting.remove(revision)
        reachable.add(revision)

    visit(heads[0])
    if reachable != set(revisions_id):
        raise BaselineError("Alembic inventory has revisions outside its single head path")
    inventory_sha = _sha_bytes(json.dumps(revisions, sort_keys=True, separators=(",", ":")).encode())
    identity = {
        "source_sha": source_sha,
        "release_slug": release_slug,
        "artifact_sha256": expected_sha256,
        "release_json_sha256": _sha_bytes(release_json),
        "outer_artifact_id": outer_artifact_id,
        "outer_artifact_digest": outer_artifact_digest,
        "run_id": run_id,
        "run_attempt": run_attempt,
    }
    return (
        {"identity": identity, "head": heads[0], "revisions_sha256": inventory_sha},
        revisions,
        revision_metadata,
    )


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise BaselineError("RELEASE.json contains duplicate keys")
        result[key] = value
    return result


def _write_fresh(path: Path, payload: dict[str, Any]) -> str:
    if not path.is_absolute() or path.exists() or path.is_symlink():
        raise BaselineError("baseline compatibility receipt path must be absolute and fresh")
    data = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                       allow_nan=False) + "\n").encode("ascii")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(descriptor)
    return _sha_bytes(data)


def _read_canonical_json(path: Path, label: str) -> tuple[dict[str, Any], bytes]:
    if not path.is_absolute():
        raise BaselineError(f"{label} path is unsafe")
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError as exc:
        raise BaselineError(f"{label} is unavailable") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size <= 0 or metadata.st_size > MAX_PROOF_BYTES:
            raise BaselineError(f"{label} size or type is invalid")
        chunks: list[bytes] = []
        remaining = MAX_PROOF_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 16_384))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) != metadata.st_size or len(raw) > MAX_PROOF_BYTES:
            raise BaselineError(f"{label} changed while reading")
    except OSError as exc:
        raise BaselineError(f"{label} is unavailable") from exc
    finally:
        os.close(descriptor)
    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError, BaselineError) as exc:
        raise BaselineError(f"{label} JSON is invalid") from exc
    if not isinstance(value, dict):
        raise BaselineError(f"{label} shape is invalid")
    canonical = (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                            allow_nan=False) + "\n").encode("ascii")
    if canonical != raw:
        raise BaselineError(f"{label} is not canonical JSON")
    return value, raw


def _expected_runtime_test_counts(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {"total", "passed", "failed", "skipped"} and value == {
        "total": len(REQUIRED_JOURNEYS), "passed": len(REQUIRED_JOURNEYS), "failed": 0, "skipped": 0,
    } and all(type(value[key]) is int for key in ("total", "passed", "failed", "skipped"))


def _expected_baseline_gate_test_counts(value: Any) -> bool:
    expected = {
        "total": len(REQUIRED_JOURNEYS),
        "passed": len(REQUIRED_JOURNEYS),
        "failed": 0,
        "skipped": 0,
        "flaky": 0,
    }
    return (
        isinstance(value, dict)
        and set(value) == set(expected)
        and all(type(value[key]) is int for key in expected)
        and value == expected
    )


def compute_database_binding_sha256(
    *,
    workflow_run_id: str,
    workflow_run_attempt: str,
    job_id: str,
    postgres_service_id_sha256: str,
    database_name: str,
    database_schema: str,
    database_oid: int,
) -> str:
    binding = {
        "schema": "platformdb-test-binding-v1",
        "workflow_run_id": workflow_run_id,
        "workflow_run_attempt": workflow_run_attempt,
        "job_id": job_id,
        "postgres_service_id_sha256": postgres_service_id_sha256,
        "database_name": database_name,
        "database_schema": database_schema,
        "database_oid": database_oid,
    }
    raw = json.dumps(binding, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                     allow_nan=False).encode("ascii")
    return _sha_bytes(raw)


def _validate_baseline_gate_receipt(
    path: Path,
    *,
    baseline: dict[str, Any],
    runtime: dict[str, Any],
) -> None:
    value, raw = _read_canonical_json(path, "baseline acceptance receipt")
    if (
        set(value) != BASELINE_GATE_RECEIPT_KEYS_V2
        or type(value.get("schema_version")) is not int or value.get("schema_version") != 2
        or value.get("kind") != "platform-candidate-acceptance"
        or value.get("status") != "passed"
        or value.get("source_sha") != baseline["identity"]["source_sha"]
        or value.get("release_slug") != baseline["identity"]["release_slug"]
        or value.get("artifact_sha256") != baseline["identity"]["artifact_sha256"]
        or value.get("outer_artifact_id") != baseline["identity"]["outer_artifact_id"]
        or value.get("outer_artifact_digest") != baseline["identity"]["outer_artifact_digest"]
        or value.get("workflow_run_id") != runtime.get("workflow_run_id")
        or value.get("workflow_run_attempt") != runtime.get("workflow_run_attempt")
        or value.get("database_binding_sha256") != runtime.get("database_binding_sha256")
        or value.get("database_oid") != runtime.get("database_oid")
        or type(value.get("database_oid")) is not int
        or not HEX_RE.fullmatch(str(value.get("database_binding_sha256", "")))
        or value.get("journeys") != REQUIRED_JOURNEYS
        or not _expected_baseline_gate_test_counts(value.get("test_counts"))
        or any(type(value.get(key)) is not str or not HEX_RE.fullmatch(value[key])
               for key in ("journey_report_sha256", "cleanup_receipt_sha256", "public_fixture_manifest_sha256"))
        or not isinstance(value.get("checks"), dict)
        or set(value["checks"]) != BASELINE_GATE_CHECKS
        or any(result != "passed" for result in value["checks"].values())
        or _sha_bytes(raw) != runtime.get("baseline_acceptance_receipt_sha256")
    ):
        raise BaselineError("runtime proof does not bind the exact pre-migration baseline receipt")


def _validate_runtime_proof(
    path: Path,
    *,
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    baseline_gate_receipt: Path,
) -> tuple[dict[str, Any], str]:
    runtime, raw = _read_canonical_json(path, "baseline runtime compatibility proof")
    if (
        set(runtime) != RUNTIME_PROOF_KEYS
        or type(runtime.get("schema_version")) is not int or runtime.get("schema_version") != 1
        or runtime.get("kind") != "platform-candidate-baseline-runtime-compatibility"
        or runtime.get("status") != "passed"
        or type(runtime.get("workflow_run_id")) is not str
        or not RUN_RE.fullmatch(runtime["workflow_run_id"])
        or type(runtime.get("workflow_run_attempt")) is not str
        or not RUN_RE.fullmatch(runtime["workflow_run_attempt"])
        or runtime.get("job_id") != "baseline-candidate-acceptance"
        or runtime.get("database_name") != "platformdb_test"
        or runtime.get("database_schema") != "platform"
        or type(runtime.get("database_oid")) is not int
        or not 1 <= runtime["database_oid"] <= 4_294_967_295
        or any(type(runtime.get(key)) is not str or not HEX_RE.fullmatch(runtime[key]) for key in (
            "postgres_service_id_sha256", "database_binding_sha256",
            "baseline_acceptance_receipt_sha256", "baseline_archive_sha256",
            "candidate_archive_sha256", "candidate_migration_receipt_sha256",
            "post_migration_acceptance_receipt_sha256", "journey_report_sha256",
            "cleanup_receipt_sha256",
        ))
        or runtime.get("baseline_source_sha") != baseline["identity"]["source_sha"]
        or runtime.get("baseline_archive_sha256") != baseline["identity"]["artifact_sha256"]
        or runtime.get("baseline_head") != baseline["head"]
        or runtime.get("pre_migration_head") != baseline["head"]
        or runtime.get("candidate_source_sha") != candidate["identity"]["source_sha"]
        or runtime.get("candidate_archive_sha256") != candidate["identity"]["artifact_sha256"]
        or runtime.get("candidate_head") != candidate["head"]
        or runtime.get("post_migration_head") != candidate["head"]
        or runtime.get("journeys") != REQUIRED_JOURNEYS
        or not _expected_runtime_test_counts(runtime.get("test_counts"))
    ):
        raise BaselineError("baseline runtime compatibility proof fields are invalid")
    if runtime["database_binding_sha256"] != compute_database_binding_sha256(
        workflow_run_id=runtime["workflow_run_id"],
        workflow_run_attempt=runtime["workflow_run_attempt"],
        job_id=runtime["job_id"],
        postgres_service_id_sha256=runtime["postgres_service_id_sha256"],
        database_name=runtime["database_name"],
        database_schema=runtime["database_schema"],
        database_oid=runtime["database_oid"],
    ):
        raise BaselineError("baseline runtime database binding digest differs")
    _validate_baseline_gate_receipt(
        baseline_gate_receipt, baseline=baseline, runtime=runtime
    )
    return runtime, _sha_bytes(raw)


def classify_revision_compatibility(
    *,
    baseline_head: str,
    baseline_revisions: list[dict[str, Any]],
    candidate_head: str,
    candidate_revisions: list[dict[str, Any]],
    candidate_revision_metadata: dict[str, dict[str, tuple[str, ...]]],
) -> tuple[str, dict[str, Any] | None]:
    """Classify exact same-head or one direct child, refusing other deltas."""
    if baseline_head == candidate_head:
        if baseline_revisions != candidate_revisions:
            raise BaselineError("candidate Alembic inventory differs from the active baseline")
        return "same_head", None

    baseline_by_revision = {record["revision"]: record for record in baseline_revisions}
    candidate_by_revision = {record["revision"]: record for record in candidate_revisions}
    added = sorted(set(candidate_by_revision) - set(baseline_by_revision))
    if len(candidate_revisions) != len(baseline_revisions) + 1 or len(added) != 1:
        raise BaselineError("candidate Alembic inventory is not one direct additive child")
    added_revision = candidate_by_revision[added[0]]
    if (
        any(candidate_by_revision.get(revision) != record
            for revision, record in baseline_by_revision.items())
        or added_revision["revision"] != candidate_head
        or added_revision["down_revision"] != [baseline_head]
        or candidate_revision_metadata.get(added_revision["revision"], {}).get("branch_labels")
        or candidate_revision_metadata.get(added_revision["revision"], {}).get("depends_on")
    ):
        raise BaselineError("candidate Alembic inventory is not one direct additive child")
    return "single_direct_child", added_revision


def run(args: argparse.Namespace) -> str:
    baseline, baseline_revisions, _ = _archive_identity(
        archive_path=args.baseline_archive, expected_sha256=args.baseline_archive_sha256,
        source_sha=args.baseline_source_sha, release_slug=args.baseline_release_slug,
        outer_artifact_id=args.baseline_outer_artifact_id,
        outer_artifact_digest=args.baseline_outer_artifact_digest,
        run_id=args.baseline_run_id, run_attempt=args.baseline_run_attempt)
    candidate, candidate_revisions, candidate_revision_metadata = _archive_identity(
        archive_path=args.candidate_archive, expected_sha256=args.candidate_archive_sha256,
        source_sha=args.candidate_source_sha, release_slug=args.candidate_release_slug,
        outer_artifact_id=args.candidate_outer_artifact_id,
        outer_artifact_digest=args.candidate_outer_artifact_digest,
        run_id=args.candidate_run_id, run_attempt=args.candidate_run_attempt)
    change_kind, added_revision = classify_revision_compatibility(
        baseline_head=baseline["head"], baseline_revisions=baseline_revisions,
        candidate_head=candidate["head"], candidate_revisions=candidate_revisions,
        candidate_revision_metadata=candidate_revision_metadata,
    )
    common = {
        "baseline": baseline["identity"],
        "candidate": candidate["identity"],
    }
    if change_kind == "same_head":
        if args.runtime_proof_file is not None and (
            args.runtime_proof_file.exists() or args.runtime_proof_file.is_symlink()
        ):
            raise BaselineError("same-head compatibility does not accept a runtime proof")
        payload = {
            "schema_version": 1,
            "kind": "platform-candidate-baseline-compatibility",
            "status": "passed",
            **common,
            "alembic": {
                "baseline_head": baseline["head"], "candidate_head": candidate["head"],
                "baseline_revisions_sha256": baseline["revisions_sha256"],
                "candidate_revisions_sha256": candidate["revisions_sha256"],
                "revision_count": len(baseline_revisions),
            },
            "checks": {"authenticated_archive_metadata": "passed", "release_manifest_identity": "passed",
                       "single_alembic_head": "passed", "exact_revision_inventory": "passed"},
        }
    else:
        if added_revision is None:
            raise BaselineError("candidate Alembic inventory change is unavailable")
        if args.runtime_proof_file is None or args.baseline_gate_receipt is None:
            raise BaselineError("runtime compatibility proof is required for a schema change")
        runtime, runtime_digest = _validate_runtime_proof(
            args.runtime_proof_file, baseline=baseline, candidate=candidate,
            baseline_gate_receipt=args.baseline_gate_receipt,
        )
        payload = {
            "schema_version": 2,
            "kind": "platform-candidate-baseline-compatibility",
            "status": "passed",
            **common,
            "alembic": {
                "baseline_head": baseline["head"], "candidate_head": candidate["head"],
                "baseline_revisions_sha256": baseline["revisions_sha256"],
                "candidate_revisions_sha256": candidate["revisions_sha256"],
                "revision_count": len(baseline_revisions),
                "candidate_revision_count": len(candidate_revisions),
                "added_revision": {
                    "revision": added_revision["revision"],
                    "down_revision": added_revision["down_revision"],
                    "path": added_revision["path"],
                    "sha256": added_revision["sha256"],
                },
            },
            "runtime_proof_sha256": runtime_digest,
            "runtime": runtime,
            "checks": {
                "authenticated_archive_metadata": "passed",
                "release_manifest_identity": "passed",
                "single_alembic_head": "passed",
                "unchanged_baseline_revision_prefix": "passed",
                "single_direct_candidate_child": "passed",
                "candidate_migration_applied": "passed",
                "baseline_runtime_on_candidate_schema": "passed",
                "fixture_cleanup": "passed",
            },
        }
    digest = _write_fresh(args.receipt_output, payload)
    return digest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-archive", type=Path, required=True)
    parser.add_argument("--baseline-archive-sha256", required=True)
    parser.add_argument("--baseline-source-sha", required=True)
    parser.add_argument("--baseline-release-slug", required=True)
    parser.add_argument("--baseline-outer-artifact-id", required=True)
    parser.add_argument("--baseline-outer-artifact-digest", required=True)
    parser.add_argument("--baseline-run-id", required=True)
    parser.add_argument("--baseline-run-attempt", required=True)
    parser.add_argument("--candidate-archive", type=Path, required=True)
    parser.add_argument("--candidate-archive-sha256", required=True)
    parser.add_argument("--candidate-source-sha", required=True)
    parser.add_argument("--candidate-release-slug", required=True)
    parser.add_argument("--candidate-outer-artifact-id", required=True)
    parser.add_argument("--candidate-outer-artifact-digest", required=True)
    parser.add_argument("--candidate-run-id", required=True)
    parser.add_argument("--candidate-run-attempt", required=True)
    parser.add_argument("--baseline-gate-receipt", type=Path)
    parser.add_argument("--runtime-proof-file", type=Path)
    parser.add_argument("--receipt-output", type=Path, required=True)
    args = parser.parse_args()
    try:
        digest = run(args)
        print(f"baseline_compatibility_receipt_sha256={digest}")
        return 0
    except (BaselineError, OSError, ValueError) as exc:
        print(f"candidate-baseline: failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
