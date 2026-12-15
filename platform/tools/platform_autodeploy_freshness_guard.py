#!/usr/bin/env python3
"""Fail closed unless the live ``dev`` branch still names the tested SHA."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any


SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_RESPONSE_BYTES = 64 * 1024


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _decode_bounded_object(raw: bytes) -> dict[str, Any] | None:
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_RESPONSE_BYTES:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _valid_expected_sha(expected_sha: str) -> bool:
    return isinstance(expected_sha, str) and SHA_RE.fullmatch(expected_sha) is not None


def validate_dev_response(raw: bytes, expected_sha: str) -> bool:
    """Return true only for a bounded GitHub branch response bound to SHA."""

    if not _valid_expected_sha(expected_sha):
        return False
    payload = _decode_bounded_object(raw)
    if payload is None:
        return False
    commit = payload.get("commit")
    return isinstance(commit, dict) and commit.get("sha") == expected_sha


def validate_dev_ref_response(raw: bytes, expected_sha: str) -> bool:
    """Return true only for an exact, bounded ``refs/heads/dev`` commit ref."""

    return _valid_expected_sha(expected_sha) and parse_dev_ref_sha(raw) == expected_sha


def parse_dev_ref_sha(raw: bytes) -> str | None:
    """Return the bounded commit SHA for the exact dev ref, or ``None``."""

    payload = _decode_bounded_object(raw)
    if payload is None or payload.get("ref") != "refs/heads/dev":
        return None
    commit = payload.get("object")
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if not isinstance(commit, dict) or commit.get("type") != "commit":
        return None
    return sha if isinstance(sha, str) and SHA_RE.fullmatch(sha) is not None else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--response", required=True)
    parser.add_argument("--response-kind", choices=("branch", "git-ref"), default="branch")
    parser.add_argument("--expected-sha", required=True)
    args = parser.parse_args(argv)
    try:
        with Path(args.response).open("rb") as stream:
            raw = stream.read(MAX_RESPONSE_BYTES + 1)
    except OSError:
        return 2
    if args.response_kind == "git-ref":
        if not _valid_expected_sha(args.expected_sha):
            print("current dev source does not match the exact tested commit", file=sys.stderr)
            return 1
        observed_sha = parse_dev_ref_sha(raw)
        if observed_sha is None:
            print("current dev ref identity is malformed", file=sys.stderr)
            return 1
        if observed_sha != args.expected_sha:
            print("current dev head differs from exact tested commit", file=sys.stderr)
            return 3
        return 0
    if not validate_dev_response(raw, args.expected_sha):
        print("current dev source does not match the exact tested commit", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
