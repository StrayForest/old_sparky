#!/usr/bin/env python3
"""Private, non-authoritative timing evidence for a guarded release."""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Any


PHASES = (
    "quiesce", "stage", "migration", "pointer_activation", "restart",
    "readiness", "nginx", "smoke", "commit", "recovery",
)
RUN_ID_RE = re.compile(r"[1-9][0-9]{0,31}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
SLUG_RE = re.compile(r"gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}")
OPERATION_RE = re.compile(r"[0-9a-f]{32}")
MAX_BYTES = 24 * 1024
MAX_MARKER_BYTES = 32 * 1024


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _binding(run_id: str, attempt: str, source_sha: str, slug: str) -> dict[str, str]:
    if (
        RUN_ID_RE.fullmatch(run_id) is None
        or RUN_ID_RE.fullmatch(attempt) is None
        or SHA_RE.fullmatch(source_sha) is None
        or SLUG_RE.fullmatch(slug) is None
        or slug != f"gha-{run_id}-{attempt}-{source_sha[:12]}"
    ):
        raise ValueError("release timing identity is invalid")
    return {"run_id": run_id, "run_attempt": attempt, "source_sha": source_sha, "release_slug": slug}


def _safe_state(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
        or info.st_size > MAX_BYTES
    ):
        raise ValueError("release timing sidecar identity is invalid")


def _write(path: Path, value: dict[str, Any], *, create: bool = False) -> None:
    parent = path.parent.lstat()
    if (
        not stat.S_ISDIR(parent.st_mode)
        or stat.S_ISLNK(parent.st_mode)
        or parent.st_uid != 0
        or parent.st_mode & 0o022
    ):
        raise ValueError("release timing sidecar directory is unsafe")
    data = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(data) > MAX_BYTES:
        raise ValueError("release timing sidecar exceeds size limit")
    if create and path.exists():
        raise FileExistsError("release timing sidecar already exists")
    fd, name = tempfile.mkstemp(prefix=".release-timing.", dir=path.parent)
    temporary = Path(name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            os.link(temporary, path, follow_symlinks=False)
            temporary.unlink()
        else:
            os.replace(temporary, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _load(path: Path, expected: dict[str, str]) -> dict[str, Any]:
    _safe_state(path)
    value = json.loads(path.read_text(encoding="ascii"), object_pairs_hook=_unique_pairs)
    keys = {"schema", "status", *expected, "operation_id", "started_at", "phases"}
    if not isinstance(value, dict) or set(value) != keys or value.get("schema") != 1:
        raise ValueError("release timing sidecar schema is invalid")
    if any(value.get(key) != item for key, item in expected.items()):
        raise ValueError("release timing sidecar binding mismatch")
    if value.get("status") not in {"collecting", "complete"}:
        raise ValueError("release timing sidecar status is invalid")
    if value.get("operation_id") is not None and OPERATION_RE.fullmatch(str(value["operation_id"])) is None:
        raise ValueError("release timing operation identity is invalid")
    phases = value.get("phases")
    if not isinstance(phases, dict) or set(phases) - set(PHASES):
        raise ValueError("release timing phase set is invalid")
    return value


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("release timing JSON has duplicate keys")
        result[key] = value
    return result


def init(args: argparse.Namespace) -> None:
    binding = _binding(args.run_id, args.run_attempt, args.source_sha, args.release_slug)
    path = Path(args.state)
    if path.name != f".release-timing-{args.release_slug}.json" or path.parent.name != "shared":
        raise ValueError("release timing sidecar path is not canonical")
    value = {
        "schema": 1, "status": "collecting", **binding, "operation_id": None,
        "started_at": _utc(), "phases": {},
    }
    if path.exists():
        _load(path, binding)
        return
    _write(path, value, create=True)


def record(args: argparse.Namespace) -> None:
    binding = _binding(args.run_id, args.run_attempt, args.source_sha, args.release_slug)
    if args.phase not in PHASES or args.edge not in {"start", "end"}:
        raise ValueError("release timing event is invalid")
    path = Path(args.state)
    value = _load(path, binding)
    if value["status"] != "collecting":
        raise ValueError("release timing sidecar is already complete")
    if args.operation_id:
        if OPERATION_RE.fullmatch(args.operation_id) is None:
            raise ValueError("release timing operation identity is invalid")
        if value["operation_id"] not in (None, args.operation_id):
            raise ValueError("release timing operation identity changed")
        value["operation_id"] = args.operation_id
    if args.edge == "end":
        existing_phase = value["phases"].get(args.phase)
        if (
            not isinstance(existing_phase, dict)
            or "start_monotonic_ns" not in existing_phase
        ):
            # A retry can begin with a fresh sidecar after an earlier
            # invocation already exported and removed its own timing file.
            # Keep this report partial instead of inventing an unmatched
            # start or writing a malformed end-only phase.
            _write(path, value)
            return
    phase = value["phases"].setdefault(args.phase, {})
    key = f"{args.edge}_at"
    if key not in phase:
        phase[key] = _utc()
        phase[f"{args.edge}_monotonic_ns"] = time.monotonic_ns()
    if "start_monotonic_ns" in phase and "end_monotonic_ns" in phase:
        duration = phase["end_monotonic_ns"] - phase["start_monotonic_ns"]
        if type(duration) is not int or duration < 0 or duration > 86_400_000_000_000:
            raise ValueError("release timing duration is invalid")
        phase["elapsed_ms"] = duration // 1_000_000
    _write(path, value)


def export(args: argparse.Namespace) -> None:
    binding = _binding(args.run_id, args.run_attempt, args.source_sha, args.release_slug)
    path = Path(args.state)
    value = _load(path, binding)
    if (
        value["status"] != "collecting"
        or OPERATION_RE.fullmatch(str(value.get("operation_id"))) is None
        or not isinstance(value.get("phases"), dict)
        or not value["phases"]
        or args.outcome not in {"passed", "failed", "review"}
    ):
        raise ValueError("release timing sidecar is incomplete")
    phases: dict[str, dict[str, Any]] = {}
    complete_count = 0
    for name, phase in value["phases"].items():
        if not isinstance(phase, dict) or set(phase) not in (
            {"start_at", "start_monotonic_ns"},
            {"start_at", "start_monotonic_ns", "end_at", "end_monotonic_ns", "elapsed_ms"},
        ):
            raise ValueError("release timing phase is malformed")
        start = phase.get("start_at")
        if not isinstance(start, str) or type(phase.get("start_monotonic_ns")) is not int:
            raise ValueError("release timing phase start is invalid")
        end = phase.get("end_at")
        elapsed = phase.get("elapsed_ms")
        if end is not None:
            if (
                not isinstance(end, str)
                or type(phase.get("end_monotonic_ns")) is not int
                or type(elapsed) is not int
                or elapsed < 0
            ):
                raise ValueError("release timing phase end is invalid")
            complete_count += 1
        phases[name] = {"start_at": start, "end_at": end, "elapsed_ms": elapsed}
    evidence = {
        "schema": 1, **binding, "operation_id": value["operation_id"],
        "outcome": args.outcome,
        "phase_status": "complete" if complete_count == len(phases) else "partial",
        "phases": phases,
    }
    raw = json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode("ascii")
    encoded = base64.b64encode(raw).decode("ascii")
    marker = f"RELEASE_PHASE_TIMING schema=1 payload_b64={encoded}"
    if len(marker.encode("ascii")) > MAX_MARKER_BYTES:
        raise ValueError("release timing marker exceeds size limit")
    value["status"] = "complete"
    _write(path, value)
    print(marker)
    path.unlink()
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "record", "export"):
        command = commands.add_parser(name)
        command.add_argument("--state", required=True)
        command.add_argument("--run-id", required=True)
        command.add_argument("--run-attempt", required=True)
        command.add_argument("--source-sha", required=True)
        command.add_argument("--release-slug", required=True)
        if name == "record":
            command.add_argument("--phase", required=True)
            command.add_argument("--edge", required=True)
            command.add_argument("--operation-id", default="")
        elif name == "export":
            command.add_argument("--outcome", required=True, choices=("passed", "failed", "review"))
    args = parser.parse_args()
    {"init": init, "record": record, "export": export}[args.command](args)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"release timing unavailable: {type(exc).__name__}", file=__import__("sys").stderr)
        raise SystemExit(2)
