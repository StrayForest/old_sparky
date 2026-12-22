#!/usr/bin/env python3
"""Compare CURRENT.md with local refs and optional operator-verified evidence."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import NamedTuple


CURRENT = Path("platform/docs/CURRENT.md")
DEV_REF = "refs/remotes/origin/dev"
REPOSITORY = "StrayForest/old_sparky"
SIGNALS = {
    "dev": "Observed dev head",
    "installed": "Installed release",
    "deploy": "Production deploy",
    "qa": "Automatic post-deploy LiveQA",
}
SHA = re.compile(r"[0-9a-f]{40}")
ATTEMPT = r"[1-9][0-9]{0,19}/[1-9][0-9]{0,5}"
SLUG = re.compile(r"gha-[1-9][0-9]{0,19}-[1-9][0-9]{0,5}-[0-9a-f]{12}")
CONCLUSION = r"success|failure|cancelled|skipped|timed_out|action_required|neutral|stale|startup_failure|unknown"
QA_REFERENCE = re.compile(rf"({ATTEMPT})(?: \+ ({ATTEMPT}))?")


class StateRecord(NamedTuple):
    observed_on: date
    source_sha: str
    reference: str
    result: str


def _read_bounded(path: Path, size_limit: int, *, private: bool = False) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or not 1 <= info.st_size <= size_limit
            or (private and (info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077))
        ):
            raise ValueError("unsafe input file")
        raw = stream.read(size_limit + 1)
        after = os.fstat(stream.fileno())
        if len(raw) != info.st_size or (after.st_mtime_ns, after.st_ctime_ns) != (info.st_mtime_ns, info.st_ctime_ns):
            raise ValueError("input file changed")
        return raw


def _record(kind: str, day: str, source_sha: str, reference: str, result: str) -> StateRecord:
    if not SHA.fullmatch(source_sha) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day, flags=re.ASCII):
        raise ValueError("invalid source or date")
    observed_on = date.fromisoformat(day)
    if observed_on > datetime.now(timezone.utc).date():
        raise ValueError("observation lies in the future")
    if kind == "dev":
        valid = reference == "refs/heads/dev" and result == "observed"
    elif kind == "installed":
        valid = bool(SLUG.fullmatch(reference)) and (
            reference.endswith(f"-{source_sha[:12]}")
            and result == "opened_release_verified"
        )
    elif kind == "deploy":
        valid = bool(re.fullmatch(ATTEMPT, reference) and re.fullmatch(rf"({CONCLUSION})/({CONCLUSION})", result))
    else:
        match = QA_REFERENCE.fullmatch(reference)
        valid = bool(match and re.fullmatch(CONCLUSION, result))
        if valid and result != "unknown":
            valid = bool(match[2]) == (result != "skipped")
    if not valid:
        raise ValueError("invalid reference or result")
    return StateRecord(observed_on, source_sha, reference, result)


def _qa_matches_deploy(qa: StateRecord, deploy: StateRecord) -> bool:
    return (
        qa.source_sha == deploy.source_sha
        and qa.reference.split(" + ", 1)[0] == deploy.reference
        and (qa.result in {"skipped", "unknown"} or deploy.result == "success/success")
    )


def _read_current(root: Path) -> dict[str, StateRecord]:
    lines = _read_bounded(root / CURRENT, 32 * 1024).decode("utf-8").splitlines()
    title = "## Release observations"
    if lines.count(title) != 1:
        raise ValueError("release observations missing or ambiguous")
    section = lines[lines.index(title) + 1:]
    rows = {}
    labels = {label: kind for kind, label in SIGNALS.items()}
    for line in section:
        if line.startswith("## "):
            break
        parts = line.split("|")
        if len(parts) < 3 or parts[1].strip() not in labels:
            continue
        kind = labels[parts[1].strip()]
        if len(parts) != 7 or parts[0] or parts[-1] or kind in rows:
            raise ValueError("malformed or duplicate release observation")
        rows[kind] = _record(kind, *(field.strip().removeprefix("`").removesuffix("`") for field in parts[2:6]))
    if rows.keys() != SIGNALS.keys() or not _qa_matches_deploy(rows["qa"], rows["deploy"]):
        raise ValueError("missing or inconsistent release observations")
    return rows


def _local_dev(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", DEV_REF],
            cwd=root,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
        )
        sha = result.stdout.decode("ascii").strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    return sha if SHA.fullmatch(sha) else None


def _current_summary(root: Path, current: dict[str, StateRecord]) -> list[str]:
    local_dev = _local_dev(root)
    if local_dev is None:
        status = "unknown (cached origin/dev unavailable)"
    elif local_dev == current["dev"].source_sha:
        status = "matches recorded dev head (cached origin/dev only)"
    else:
        status = "review needed (cached origin/dev differs from recorded dev head)"
    return [
        f"CURRENT.md: {status}",
        f"recorded installed source: {current['installed'].source_sha[:12]}; "
        f"deploy workflow/job: {current['deploy'].result}; automatic post-deploy LiveQA: {current['qa'].result} "
        "(remote and production state unchecked)",
    ]


def current_state_summary(root: Path) -> list[str]:
    """Advisory context output without fetching, contacting production or writing."""
    try:
        current = _read_current(root)
    except (OSError, ValueError):
        return ["CURRENT.md: unknown (release observations unavailable or invalid)"]
    return _current_summary(root, current)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate evidence field")
    return value


def _read_evidence(path: Path) -> dict[str, StateRecord]:
    value = json.loads(_read_bounded(path, 4096, private=True).decode("ascii"), object_pairs_hook=_unique_object)
    if not isinstance(value, dict) or type(value.get("schema")) is not int or value.pop("schema") != 1:
        raise ValueError("invalid evidence envelope")
    if value.pop("repository", None) != REPOSITORY or not value or value.keys() - SIGNALS.keys():
        raise ValueError("unexpected evidence identity or signal")
    evidence = {}
    fields = ("observed_on", "source_sha", "reference", "result")
    for kind, row in value.items():
        if not isinstance(row, dict) or set(row) != set(fields) or any(type(item) is not str for item in row.values()):
            raise ValueError("invalid evidence record")
        evidence[kind] = _record(kind, *(row[field] for field in fields))
    return evidence


def _compare_evidence(current: dict[str, StateRecord], evidence: dict[str, StateRecord]) -> list[str]:
    lines = []
    deploy = evidence.get("deploy", current["deploy"])
    for kind in SIGNALS:
        if kind not in evidence:
            continue
        row = evidence[kind]
        pinned = current[kind]
        if row.observed_on < pinned.observed_on:
            status = "stale observation"
        elif "unknown" in row.result.split("/"):
            status = "incomplete observation"
        elif kind == "qa" and (deploy.observed_on < current["deploy"].observed_on or not _qa_matches_deploy(row, deploy)):
            status = "unbound QA observation"
        elif row[1:] == pinned[1:]:
            status = "matches recorded observation"
        elif row.observed_on == pinned.observed_on:
            status = "differs on the same UTC day (order unproven)"
        else:
            status = "differs from recorded observation (review needed)"
        lines.append(f"{SIGNALS[kind]}: {status} (operator-supplied evidence)")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--evidence", type=Path, help="private JSON with one or more independently verified observations")
    args = parser.parse_args()
    try:
        current = _read_current(args.repo_root)
    except (OSError, ValueError):
        print("CURRENT.md: unknown (release observations unavailable or invalid)")
        return 2
    print(*_current_summary(args.repo_root, current), sep="\n")
    if args.evidence is not None:
        try:
            evidence = _read_evidence(args.evidence)
        except (OSError, ValueError, RecursionError):
            print("Supplied evidence: unknown (unavailable, unsafe or invalid input)")
            return 2
        print(*_compare_evidence(current, evidence), sep="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
