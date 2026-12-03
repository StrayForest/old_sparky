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


def _revision_record(data: bytes, path: str) -> dict[str, Any]:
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
                if name in {"revision", "down_revision"}:
                    if name in declarations:
                        raise BaselineError("Alembic revision declaration is duplicated")
                    declarations[name] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
            if name in {"revision", "down_revision"}:
                if name in declarations:
                    raise BaselineError("Alembic revision declaration is duplicated")
                declarations[name] = node.value
    if "revision" not in declarations:
        raise BaselineError("Alembic revision identifier is missing")
    revision = _decode_scalar(declarations["revision"], "revision")
    down_revision = _decode_down_revision(declarations.get("down_revision"))
    if revision is None:
        raise BaselineError("Alembic revision identifier is invalid")
    return {"revision": revision, "down_revision": list(down_revision), "path": path,
            "sha256": _sha_bytes(data)}


def _archive_identity(
    *, archive_path: Path, expected_sha256: str, source_sha: str, release_slug: str,
    outer_artifact_id: str, outer_artifact_digest: str, run_id: str, run_attempt: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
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
                    revisions.append(_revision_record(content, relative))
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
    return {"identity": identity, "head": heads[0], "revisions_sha256": inventory_sha}, revisions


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


def run(args: argparse.Namespace) -> str:
    baseline, baseline_revisions = _archive_identity(
        archive_path=args.baseline_archive, expected_sha256=args.baseline_archive_sha256,
        source_sha=args.baseline_source_sha, release_slug=args.baseline_release_slug,
        outer_artifact_id=args.baseline_outer_artifact_id,
        outer_artifact_digest=args.baseline_outer_artifact_digest,
        run_id=args.baseline_run_id, run_attempt=args.baseline_run_attempt)
    candidate, candidate_revisions = _archive_identity(
        archive_path=args.candidate_archive, expected_sha256=args.candidate_archive_sha256,
        source_sha=args.candidate_source_sha, release_slug=args.candidate_release_slug,
        outer_artifact_id=args.candidate_outer_artifact_id,
        outer_artifact_digest=args.candidate_outer_artifact_digest,
        run_id=args.candidate_run_id, run_attempt=args.candidate_run_attempt)
    if baseline["head"] != candidate["head"] or baseline_revisions != candidate_revisions:
        raise BaselineError("candidate Alembic inventory differs from the active baseline")
    payload = {
        "schema_version": 1,
        "kind": "platform-candidate-baseline-compatibility",
        "status": "passed",
        "baseline": baseline["identity"],
        "candidate": candidate["identity"],
        "alembic": {
            "baseline_head": baseline["head"], "candidate_head": candidate["head"],
            "baseline_revisions_sha256": baseline["revisions_sha256"],
            "candidate_revisions_sha256": candidate["revisions_sha256"],
            "revision_count": len(baseline_revisions),
        },
        "checks": {"authenticated_archive_metadata": "passed", "release_manifest_identity": "passed",
                   "single_alembic_head": "passed", "exact_revision_inventory": "passed"},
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
