#!/usr/bin/env python3
"""Write bounded, source-bound timing evidence for Web hermetic CI phases."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time


SCHEMA = 1
MAX_REPORT_BYTES = 64 * 1024
PHASES = {"build", "auth", "smoke", "progressive", "ssr", "webkit", "source-contract"}
REPORT_PHASES = {
    "timing-build.json": ("build",),
    "timing-core.json": ("source-contract", "auth", "progressive", "ssr", "webkit"),
    "timing-smoke-desktop-mobile.json": ("smoke",),
    "timing-smoke-wide-tablet.json": ("smoke",),
}
SMOKE_REPORTS = {
    "smoke-summary-desktop-mobile.json": ("desktop-mobile", ("desktop", "mobile-layout")),
    "smoke-summary-wide-tablet.json": ("wide-tablet", ("wide-1300", "tablet-820")),
}


def _identity() -> dict[str, object]:
    source_sha = os.environ.get("GITHUB_SHA", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if re.fullmatch(r"[0-9a-f]{40}", source_sha) is None:
        raise ValueError("source SHA is malformed")
    if re.fullmatch(r"[1-9][0-9]{0,19}", run_id) is None:
        raise ValueError("workflow run ID is malformed")
    if re.fullmatch(r"[1-9][0-9]{0,5}", attempt) is None:
        raise ValueError("workflow run attempt is malformed")
    return {"schema": SCHEMA, "source_sha": source_sha, "run_id": run_id, "run_attempt": attempt}


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("timing report contains duplicate fields")
        result[key] = value
    return result


def _read_json(path: Path) -> object:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise ValueError("timing report is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or not 1 <= metadata.st_size <= MAX_REPORT_BYTES
    ):
        raise ValueError("timing report metadata is unsafe")
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)


def _record(path: Path, phase: str, elapsed_ms: int, status: str) -> None:
    if phase not in PHASES or status not in {"success", "failure"}:
        raise ValueError("phase timing fields are invalid")
    identity = _identity()
    if path.is_symlink():
        raise ValueError("timing report path is unsafe")
    if path.exists():
        report = _read_json(path)
        if not isinstance(report, dict) or set(report) != {"identity", "phases"}:
            raise ValueError("timing report shape is invalid")
        if report["identity"] != identity or not isinstance(report["phases"], list):
            raise ValueError("timing report identity is inconsistent")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        report = {"identity": identity, "phases": []}
    if any(item.get("name") == phase for item in report["phases"] if isinstance(item, dict)):
        raise ValueError("timing phase was recorded more than once")
    report["phases"].append({"name": phase, "duration_ms": elapsed_ms, "status": status})
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def run_phase(path: Path, phase: str, command: list[str]) -> int:
    started = time.monotonic_ns()
    completed = subprocess.run(command, check=False)
    elapsed_ms = max(0, (time.monotonic_ns() - started) // 1_000_000)
    try:
        _record(path, phase, elapsed_ms, "success" if completed.returncode == 0 else "failure")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"web phase timing evidence rejected: {exc}", file=sys.stderr)
        return 2
    return completed.returncode


def verify_aggregate(directory: Path, output: Path) -> None:
    identity = _identity()
    if directory.is_symlink() or not directory.is_dir() or output.exists() or output.is_symlink():
        raise ValueError("timing aggregate paths are unsafe")
    expected_files = set(REPORT_PHASES) | set(SMOKE_REPORTS)
    if {path.name for path in directory.iterdir()} != expected_files:
        raise ValueError("timing report inventory is incomplete or unexpected")
    merged: dict[str, int] = {}
    for filename, expected_phases in REPORT_PHASES.items():
        path = directory / filename
        if path.is_symlink() or not path.is_file():
            raise ValueError("timing report is unavailable")
        report = _read_json(path)
        if not isinstance(report, dict) or set(report) != {"identity", "phases"} or report["identity"] != identity:
            raise ValueError("timing report source/run/attempt binding does not match")
        phases = report["phases"]
        if not isinstance(phases, list) or tuple(item.get("name") for item in phases if isinstance(item, dict)) != expected_phases:
            raise ValueError("timing phase inventory does not match")
        for item in phases:
            if (
                not isinstance(item, dict)
                or set(item) != {"name", "duration_ms", "status"}
                or type(item["duration_ms"]) is not int
                or not 0 <= item["duration_ms"] <= 45 * 60 * 1000
                or item["status"] != "success"
            ):
                raise ValueError("timing phase did not complete successfully")
            merged[f"{filename}:{item['name']}"] = item["duration_ms"]
    smoke_reports: dict[str, object] = {}
    smoke_shards: dict[str, object] = {}
    for filename, (shard, expected_projects) in SMOKE_REPORTS.items():
        path = directory / filename
        if path.is_symlink() or not path.is_file():
            raise ValueError("smoke summary is unavailable")
        report = _read_json(path)
        if (
            not isinstance(report, dict)
            or set(report) != {
                "schema", "identity", "shard", "expected_projects", "status",
                "expected_test_count", "executed_test_count", "test_id_digest", "projects",
            }
            or report.get("schema") != 1
            or report.get("identity") != identity
            or report.get("shard") != shard
            or report.get("expected_projects") != list(expected_projects)
            or report.get("status") != "success"
            or type(report.get("expected_test_count")) is not int
            or report["expected_test_count"] <= 0
            or report.get("executed_test_count") != report["expected_test_count"]
            or not isinstance(report.get("test_id_digest"), str)
            or re.fullmatch(r"[0-9a-f]{64}", report["test_id_digest"]) is None
            or not isinstance(report.get("projects"), dict)
            or set(report["projects"]) != set(expected_projects)
        ):
            raise ValueError("smoke summary identity or project inventory does not match")
        summary_test_count = 0
        for project in expected_projects:
            counts = report["projects"][project]
            if (
                not isinstance(counts, dict)
                or set(counts) != {"total", "passed", "skipped", "failed", "flaky"}
                or any(type(counts[key]) is not int or counts[key] < 0 for key in counts)
                or counts["total"] <= 0
                or counts["total"] != counts["passed"] + counts["skipped"] + counts["failed"]
                or counts["failed"] != 0
                or counts["flaky"] != 0
                or counts["passed"] <= 0
            ):
                raise ValueError("smoke summary is empty or contains failed/flaky tests")
            summary_test_count += counts["total"]
            smoke_reports[project] = counts
        if summary_test_count != report["expected_test_count"]:
            raise ValueError("smoke summary project counts do not cover the exact test inventory")
        smoke_shards[shard] = {
            "expected_test_count": report["expected_test_count"],
            "executed_test_count": report["executed_test_count"],
            "test_id_digest": report["test_id_digest"],
        }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {"identity": identity, "phases_ms": merged, "smoke_shards": smoke_shards, "smoke_projects": smoke_reports},
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    os.chmod(output, 0o600)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command_name", required=True)
    run = commands.add_parser("run")
    run.add_argument("--report", type=Path, required=True)
    run.add_argument("--phase", choices=sorted(PHASES), required=True)
    run.add_argument("command", nargs=argparse.REMAINDER)
    aggregate = commands.add_parser("aggregate")
    aggregate.add_argument("--directory", type=Path, required=True)
    aggregate.add_argument("--output", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command_name == "aggregate":
            verify_aggregate(args.directory, args.output)
            return 0
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            print("web phase timing requires a command", file=sys.stderr)
            return 2
        return run_phase(args.report, args.phase, command)
    except OSError as exc:
        print(f"web phase command could not start: {exc}", file=sys.stderr)
        return 127


if __name__ == "__main__":
    raise SystemExit(main())
