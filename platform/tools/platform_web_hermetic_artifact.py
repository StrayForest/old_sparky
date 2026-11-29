#!/usr/bin/env python3
"""Create and verify the source-bound Next build shared by Web CI runners."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile


KIND = "platform-web-hermetic-build"
SCHEMA = 1
ROOTS = ("standalone", "static", "public")
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 100_000


class ArtifactError(ValueError):
    """A closed Web build artifact failed identity or inventory validation."""


def _identity(source_sha: str, run_id: str, run_attempt: str) -> dict[str, str]:
    if re.fullmatch(r"[0-9a-f]{40}", source_sha) is None:
        raise ArtifactError("source SHA is malformed")
    if re.fullmatch(r"[1-9][0-9]{0,19}", run_id) is None:
        raise ArtifactError("workflow run ID is malformed")
    if re.fullmatch(r"[1-9][0-9]{0,5}", run_attempt) is None:
        raise ArtifactError("workflow run attempt is malformed")
    return {
        "source_sha": source_sha,
        "run_id": run_id,
        "run_attempt": run_attempt,
    }


def _safe_root(path: Path) -> Path:
    try:
        resolved = path.resolve(strict=True)
        metadata = path.lstat()
    except OSError as exc:
        raise ArtifactError("build artifact root is unavailable") from exc
    if path != resolved or not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise ArtifactError("build artifact root is unsafe")
    return resolved


def _safe_output(path: Path) -> Path:
    if not path.is_absolute() or path.exists() or path.is_symlink():
        raise ArtifactError("artifact output must be a fresh absolute path")
    try:
        parent = path.parent.resolve(strict=True)
        metadata = path.parent.lstat()
    except OSError as exc:
        raise ArtifactError("artifact output parent is unavailable") from exc
    if path.parent != parent or not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise ArtifactError("artifact output parent is unsafe")
    return path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _archive_entries(root: Path) -> list[tuple[str, Path, bool, int]]:
    entries: list[tuple[str, Path, bool, int]] = []
    try:
        top_level = {child.name for child in root.iterdir()}
    except OSError as exc:
        raise ArtifactError("build artifact inventory is unavailable") from exc
    if top_level != set(ROOTS):
        raise ArtifactError("build artifact must contain only standalone, static and public")

    for root_name in ROOTS:
        root_path = root / root_name
        metadata = root_path.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
            raise ArtifactError("build artifact root inventory is unsafe")
        entries.append((root_name, root_path, True, stat.S_IMODE(metadata.st_mode)))
        for current, directory_names, file_names in os.walk(root_path, followlinks=False):
            current_path = Path(current)
            directory_names.sort()
            file_names.sort()
            for name in directory_names:
                child = current_path / name
                info = child.lstat()
                if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                    raise ArtifactError("build artifact contains a link or non-directory")
                entries.append((child.relative_to(root).as_posix(), child, True, stat.S_IMODE(info.st_mode)))
            for name in file_names:
                child = current_path / name
                info = child.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or stat.S_ISLNK(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
                ):
                    raise ArtifactError("build artifact contains an unsafe file")
                entries.append((child.relative_to(root).as_posix(), child, False, stat.S_IMODE(info.st_mode)))
    if len(entries) > MAX_ARCHIVE_MEMBERS:
        raise ArtifactError("build artifact member count exceeds the limit")
    return sorted(entries, key=lambda item: item[0])


def create_bundle(
    source_root: Path,
    bundle_path: Path,
    manifest_path: Path,
    *,
    source_sha: str,
    run_id: str,
    run_attempt: str,
) -> dict[str, object]:
    identity = _identity(source_sha, run_id, run_attempt)
    root = _safe_root(source_root)
    bundle_path = _safe_output(bundle_path)
    manifest_path = _safe_output(manifest_path)
    if bundle_path == manifest_path:
        raise ArtifactError("bundle and manifest paths must differ")
    entries = _archive_entries(root)

    try:
        with bundle_path.open("xb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive:
                    for relative, path, is_directory, mode in entries:
                        info = tarfile.TarInfo(relative + ("/" if is_directory else ""))
                        info.type = tarfile.DIRTYPE if is_directory else tarfile.REGTYPE
                        info.mode = mode & 0o777
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        info.mtime = 0
                        if is_directory:
                            info.size = 0
                            archive.addfile(info)
                        else:
                            info.size = path.stat(follow_symlinks=False).st_size
                            with path.open("rb") as payload:
                                archive.addfile(info, payload)
    except OSError as exc:
        bundle_path.unlink(missing_ok=True)
        raise ArtifactError("build bundle could not be written") from exc

    size = bundle_path.stat().st_size
    if size <= 0 or size > MAX_ARCHIVE_BYTES:
        bundle_path.unlink(missing_ok=True)
        raise ArtifactError("build bundle size is outside the allowed range")
    digest = _sha256(bundle_path)
    manifest: dict[str, object] = {
        "schema": SCHEMA,
        "kind": KIND,
        **identity,
        "bundle_sha256": digest,
        "bundle_size_bytes": size,
    }
    _write_manifest(manifest_path, manifest)
    return manifest


def _write_manifest(path: Path, manifest: dict[str, object]) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(manifest, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
    except OSError as exc:
        raise ArtifactError("artifact manifest could not be written") from exc


def _validate_member_name(name: str) -> tuple[str, ...]:
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        raise ArtifactError("build bundle contains an invalid member path")
    path = PurePosixPath(name)
    parts = path.parts
    if path.is_absolute() or not parts or any(part in {"", ".", ".."} for part in parts):
        raise ArtifactError("build bundle contains an unsafe member path")
    if parts[0] not in ROOTS:
        raise ArtifactError("build bundle contains an unexpected top-level member")
    return parts


def _read_manifest(path: Path) -> dict[str, object]:
    if path.is_symlink() or not path.is_file():
        raise ArtifactError("artifact manifest is unavailable")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ArtifactError("artifact manifest is malformed") from exc
    expected = {
        "schema", "kind", "source_sha", "run_id", "run_attempt",
        "bundle_sha256", "bundle_size_bytes",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise ArtifactError("artifact manifest fields are invalid")
    if value.get("schema") != SCHEMA or value.get("kind") != KIND:
        raise ArtifactError("artifact manifest schema is unsupported")
    if any(type(value.get(key)) is not str for key in ("source_sha", "run_id", "run_attempt")):
        raise ArtifactError("artifact manifest identity fields are malformed")
    _identity(value["source_sha"], value["run_id"], value["run_attempt"])
    if re.fullmatch(r"[0-9a-f]{64}", str(value.get("bundle_sha256"))) is None:
        raise ArtifactError("artifact bundle digest is malformed")
    if type(value.get("bundle_size_bytes")) is not int or not 1 <= value["bundle_size_bytes"] <= MAX_ARCHIVE_BYTES:
        raise ArtifactError("artifact bundle size is malformed")
    return value


def verify_bundle(
    bundle_path: Path,
    manifest_path: Path,
    destination: Path,
    *,
    source_sha: str,
    run_id: str,
    run_attempt: str,
) -> None:
    expected_identity = _identity(source_sha, run_id, run_attempt)
    bundle = bundle_path.resolve(strict=True)
    if bundle_path.is_symlink() or not bundle.is_file():
        raise ArtifactError("build bundle is unavailable")
    manifest = _read_manifest(manifest_path)
    if any(manifest.get(key) != value for key, value in expected_identity.items()):
        raise ArtifactError("build bundle source/run/attempt binding does not match")
    if bundle.stat().st_size != manifest["bundle_size_bytes"]:
        raise ArtifactError("build bundle size does not match its manifest")
    digest = _sha256(bundle)
    if digest != manifest["bundle_sha256"]:
        raise ArtifactError("build bundle digest does not match its manifest")
    if not destination.is_absolute() or destination.exists() or destination.is_symlink():
        raise ArtifactError("build bundle destination must be fresh and absolute")
    try:
        parent = destination.parent.resolve(strict=True)
        parent_metadata = destination.parent.lstat()
    except OSError as exc:
        raise ArtifactError("build bundle destination parent is unavailable") from exc
    if destination.parent != parent or not stat.S_ISDIR(parent_metadata.st_mode) or stat.S_ISLNK(parent_metadata.st_mode):
        raise ArtifactError("build bundle destination parent is unsafe")

    try:
        with tarfile.open(bundle, mode="r:gz") as archive:
            members = archive.getmembers()
            if not members or len(members) > MAX_ARCHIVE_MEMBERS:
                raise ArtifactError("build bundle member inventory is invalid")
            paths: dict[str, tarfile.TarInfo] = {}
            for member in members:
                _validate_member_name(member.name.rstrip("/"))
                key = member.name.rstrip("/")
                if key in paths:
                    raise ArtifactError("build bundle contains duplicate members")
                if not (member.isdir() or member.isreg()):
                    raise ArtifactError("build bundle contains a link or special file")
                if member.mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
                    raise ArtifactError("build bundle contains unsafe file mode bits")
                paths[key] = member
            for root_name in ROOTS:
                if root_name not in paths or not paths[root_name].isdir():
                    raise ArtifactError("build bundle root inventory is incomplete")
            server = paths.get("standalone/server.js")
            if server is None or not server.isreg() or server.size <= 0:
                raise ArtifactError("build bundle standalone server is missing")
            if sum(member.size for member in members if member.isreg()) > MAX_ARCHIVE_BYTES:
                raise ArtifactError("build bundle expands beyond the allowed size")

            destination.mkdir(mode=0o700)
            for key, member in sorted(paths.items(), key=lambda item: (len(PurePosixPath(item[0]).parts), item[0])):
                target = destination.joinpath(*PurePosixPath(key).parts)
                if member.isdir():
                    target.mkdir(mode=0o755, parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise ArtifactError("build bundle file content is unavailable")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(target, flags, member.mode & 0o755 or 0o644)
                with os.fdopen(descriptor, "wb") as output, source:
                    while block := source.read(1024 * 1024):
                        output.write(block)
    except (OSError, tarfile.TarError, ArtifactError) as exc:
        if destination.exists() and not destination.is_symlink():
            import shutil

            shutil.rmtree(destination)
        if isinstance(exc, ArtifactError):
            raise
        raise ArtifactError("build bundle could not be inspected or extracted") from exc

    extracted_roots = {path.name for path in destination.iterdir()}
    if extracted_roots != set(ROOTS):
        import shutil

        shutil.rmtree(destination)
        raise ArtifactError("extracted build inventory does not match")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("--source-root", type=Path, required=True)
    create.add_argument("--bundle", type=Path, required=True)
    create.add_argument("--manifest", type=Path, required=True)
    create.add_argument("--source-sha", required=True)
    create.add_argument("--run-id", required=True)
    create.add_argument("--run-attempt", required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("--bundle", type=Path, required=True)
    verify.add_argument("--manifest", type=Path, required=True)
    verify.add_argument("--destination", type=Path, required=True)
    verify.add_argument("--source-sha", required=True)
    verify.add_argument("--run-id", required=True)
    verify.add_argument("--run-attempt", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "create":
            manifest = create_bundle(
                args.source_root,
                args.bundle,
                args.manifest,
                source_sha=args.source_sha,
                run_id=args.run_id,
                run_attempt=args.run_attempt,
            )
            print(json.dumps({"status": "created", "bundle_size_bytes": manifest["bundle_size_bytes"]}))
        else:
            verify_bundle(
                args.bundle,
                args.manifest,
                args.destination,
                source_sha=args.source_sha,
                run_id=args.run_id,
                run_attempt=args.run_attempt,
            )
            print(json.dumps({"status": "verified"}))
    except ArtifactError as exc:
        print(f"web hermetic artifact rejected: {exc}", file=__import__("sys").stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
