#!/usr/bin/env python3
"""Bounded, read-only public availability sampling during a release operation."""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


ORIGIN = "https://old-sparky.com"
ENDPOINTS = (("web", "/"), ("api_public_read", "/api/v1/content/patch-index"))
INTERVAL_SECONDS = 15.0
REQUEST_TIMEOUT_SECONDS = 4.0
MAX_DURATION_SECONDS = 2200.0
MAX_SAMPLE_ROUNDS = 150
MAX_BYTES = 256 * 1024
MAX_MARKER_BYTES = 32 * 1024
RUN_ID_RE = re.compile(r"[1-9][0-9]{0,31}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
SLUG_RE = re.compile(r"gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request: Request, fp: Any, code: int, msg: str, headers: Any, new_url: str) -> None:
        return None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _binding(run_id: str, run_attempt: str, source_sha: str, release_slug: str) -> dict[str, str]:
    if (
        RUN_ID_RE.fullmatch(run_id) is None
        or RUN_ID_RE.fullmatch(run_attempt) is None
        or SHA_RE.fullmatch(source_sha) is None
        or SLUG_RE.fullmatch(release_slug) is None
        or release_slug != f"gha-{run_id}-{run_attempt}-{source_sha[:12]}"
    ):
        raise ValueError("availability evidence identity is invalid")
    return {
        "run_id": run_id,
        "run_attempt": run_attempt,
        "source_sha": source_sha,
        "release_slug": release_slug,
    }


def _probe(path: str, opener: Any = None) -> dict[str, Any]:
    """GET one fixed path; never read or retain the response body."""
    client = opener or build_opener(_NoRedirect())
    request = Request(
        ORIGIN + path,
        headers={"Accept": "text/html, application/json", "User-Agent": "OldSparky-release-availability/1"},
        method="GET",
    )
    started = time.monotonic_ns()
    outcome = "network_error"
    status: int | None = None
    try:
        response = client.open(request, timeout=REQUEST_TIMEOUT_SECONDS)
        try:
            status = int(response.status)
            outcome = "http_success" if 200 <= status < 300 else "http_failure"
        finally:
            response.close()
    except HTTPError as exc:
        status = int(exc.code)
        outcome = "http_success" if 200 <= status < 300 else "http_failure"
        exc.close()
    except TimeoutError:
        outcome = "timeout"
    except URLError as exc:
        reason = getattr(exc, "reason", None)
        outcome = "timeout" if isinstance(reason, TimeoutError) else "network_error"
    except OSError:
        outcome = "network_error"
    finished = time.monotonic_ns()
    return {
        "endpoint": path,
        "outcome": outcome,
        "http_status": status,
        "latency_ms": max(0, (finished - started) // 1_000_000),
    }


def _write_snapshot(path: Path, payload: dict[str, Any]) -> None:
    data = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(data) > MAX_BYTES:
        raise ValueError("availability evidence exceeds its size limit")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def run_probe(args: argparse.Namespace) -> int:
    if (
        RUN_ID_RE.fullmatch(args.run_id) is None
        or RUN_ID_RE.fullmatch(args.run_attempt) is None
        or SHA_RE.fullmatch(args.source_sha) is None
        or SLUG_RE.fullmatch(args.release_slug) is None
        or args.release_slug != f"gha-{args.run_id}-{args.run_attempt}-{args.source_sha[:12]}"
    ):
        raise SystemExit("availability probe identity is invalid")
    output = Path(args.output)
    stop_file = Path(args.stop_file)
    start_ns = time.monotonic_ns()
    payload: dict[str, Any] = {
        "schema": 1,
        "status": "running",
        "origin": ORIGIN,
        "run_id": args.run_id,
        "run_attempt": args.run_attempt,
        "source_sha": args.source_sha,
        "release_slug": args.release_slug,
        "started_at": _utc_now(),
        "samples": [],
    }
    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="release-availability")
    try:
        for round_index in range(MAX_SAMPLE_ROUNDS):
            if stop_file.exists() or (time.monotonic_ns() - start_ns) >= MAX_DURATION_SECONDS * 1_000_000_000:
                break
            round_started_ns = time.monotonic_ns()
            futures = [executor.submit(_probe, endpoint) for _, endpoint in ENDPOINTS]
            results = []
            for (_, endpoint), future in zip(ENDPOINTS, futures, strict=True):
                try:
                    results.append(future.result(timeout=REQUEST_TIMEOUT_SECONDS + 1))
                except TimeoutError:
                    results.append({
                        "endpoint": endpoint, "outcome": "timeout",
                        "http_status": None, "latency_ms": None,
                    })
            for (name, _), result in zip(ENDPOINTS, results, strict=True):
                payload["samples"].append({
                    "sequence": round_index,
                    "endpoint_name": name,
                    "observed_at": _utc_now(),
                    "elapsed_ms": max(0, (time.monotonic_ns() - start_ns) // 1_000_000),
                    **result,
                })
            payload["status"] = "sampling"
            _write_snapshot(output, payload)
            remaining = INTERVAL_SECONDS - (time.monotonic_ns() - round_started_ns) / 1_000_000_000
            if remaining > 0:
                time.sleep(min(remaining, 1.0))
                while remaining > 1.0 and not stop_file.exists():
                    remaining -= 1.0
                    time.sleep(min(remaining, 1.0))
        payload["status"] = "complete" if output.exists() else "unavailable"
        payload["finished_at"] = _utc_now()
        payload["elapsed_ms"] = max(0, (time.monotonic_ns() - start_ns) // 1_000_000)
        _write_snapshot(output, payload)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return 0


def _read_json(path: Path) -> dict[str, Any]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_size > MAX_BYTES:
        raise ValueError("availability evidence file is unsafe")
    value = json.loads(path.read_text(encoding="ascii"), object_pairs_hook=_unique_pairs)
    if not isinstance(value, dict):
        raise ValueError("availability evidence is malformed")
    return value


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("availability evidence contains duplicate keys")
        result[key] = value
    return result


def _bound_probe(path: Path, binding: dict[str, str]) -> dict[str, Any] | None:
    try:
        value = _read_json(path)
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError):
        return None
    expected = {
        "schema", "status", "origin", "run_id", "run_attempt", "source_sha",
        "release_slug", "started_at", "samples",
    }
    if set(value) not in (expected, expected | {"finished_at", "elapsed_ms"}) or (
        value.get("schema") != 1
        or value.get("origin") != ORIGIN
        or any(value.get(key) != item for key, item in binding.items())
        or value.get("status") not in {"running", "sampling", "complete", "unavailable"}
        or not isinstance(value.get("samples"), list)
        or len(value["samples"]) > MAX_SAMPLE_ROUNDS * len(ENDPOINTS)
    ):
        return None
    endpoint_by_name = dict(ENDPOINTS)
    prior_elapsed = -1
    for sample in value["samples"]:
        if (
            not isinstance(sample, dict)
            or set(sample) != {
                "sequence", "endpoint_name", "observed_at", "elapsed_ms", "endpoint",
                "outcome", "http_status", "latency_ms",
            }
            or type(sample.get("sequence")) is not int
            or not 0 <= sample["sequence"] < MAX_SAMPLE_ROUNDS
            or sample.get("endpoint_name") not in {name for name, _ in ENDPOINTS}
            or sample.get("endpoint") not in {path for _, path in ENDPOINTS}
            or endpoint_by_name.get(sample.get("endpoint_name")) != sample.get("endpoint")
            or sample.get("outcome") not in {"http_success", "http_failure", "timeout", "network_error"}
            or type(sample.get("elapsed_ms")) is not int
            or sample["elapsed_ms"] < prior_elapsed
            or sample["http_status"] is not None
            and (type(sample["http_status"]) is not int or not 100 <= sample["http_status"] <= 599)
            or sample["latency_ms"] is not None
            and (type(sample["latency_ms"]) is not int or not 0 <= sample["latency_ms"] <= 10_000)
        ):
            return None
        try:
            observed = datetime.fromisoformat(sample["observed_at"].replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            return None
        if observed.tzinfo is None:
            return None
        prior_elapsed = sample["elapsed_ms"]
    return value


def _timing_from_marker(path: Path, binding: dict[str, str]) -> dict[str, Any] | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_size > MAX_MARKER_BYTES:
            return None
        lines = path.read_bytes().splitlines(keepends=True)
    except OSError:
        return None
    if len(lines) != 1:
        return None
    unavailable = re.fullmatch(
        rb"RELEASE_PHASE_TIMING schema=1 status=unavailable reason=(missing|invalid) "
        rb"run_id=([1-9][0-9]{0,31}) run_attempt=([1-9][0-9]{0,31}) "
        rb"source_sha=([0-9a-f]{40}) release_slug=(gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12})\n",
        lines[0],
    )
    if unavailable is not None:
        if (
            unavailable.group(2).decode() != binding["run_id"]
            or unavailable.group(3).decode() != binding["run_attempt"]
            or unavailable.group(4).decode() != binding["source_sha"]
            or unavailable.group(5).decode() != binding["release_slug"]
        ):
            return None
        return {"status": "unavailable", "reason": unavailable.group(1).decode()}
    marker = re.fullmatch(rb"RELEASE_PHASE_TIMING schema=1 payload_b64=([A-Za-z0-9+/]+={0,2})\n", lines[0])
    if marker is None:
        return None
    try:
        value = json.loads(base64.b64decode(marker.group(1), validate=True).decode("ascii"), object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or set(value) != {
        "schema", "run_id", "run_attempt", "source_sha", "release_slug", "operation_id",
        "outcome", "phase_status", "phases",
    } or value.get("schema") != 1 or any(value.get(key) != item for key, item in binding.items()):
        return None
    if (
        not isinstance(value.get("operation_id"), str)
        or re.fullmatch(r"[0-9a-f]{32}", value["operation_id"]) is None
        or value.get("outcome") not in {"passed", "failed", "review"}
        or value.get("phase_status") not in {"complete", "partial"}
        or not isinstance(value.get("phases"), dict)
        or not 0 < len(value["phases"]) <= len(ENDPOINTS) + 9
    ):
        return None
    allowed_phases = {
        "quiesce", "stage", "migration", "pointer_activation", "restart",
        "readiness", "nginx", "smoke", "commit", "recovery",
    }
    if not 0 < len(value["phases"]) <= len(allowed_phases):
        return None
    for name, phase in value["phases"].items():
        if name not in allowed_phases or not isinstance(phase, dict) or set(phase) != {
            "start_at", "end_at", "elapsed_ms",
        }:
            return None
        if (
            not isinstance(phase["start_at"], str)
            or (phase["end_at"] is not None and not isinstance(phase["end_at"], str))
            or (phase["elapsed_ms"] is not None and (type(phase["elapsed_ms"]) is not int or phase["elapsed_ms"] < 0))
            or (phase["end_at"] is None) != (phase["elapsed_ms"] is None)
        ):
            return None
        for key in ("start_at", "end_at"):
            if phase[key] is None:
                continue
            try:
                timestamp = datetime.fromisoformat(phase[key].replace("Z", "+00:00"))
            except (AttributeError, TypeError, ValueError):
                return None
            if timestamp.tzinfo is None:
                return None
    return value


def collect(args: argparse.Namespace) -> int:
    binding = _binding(args.run_id, args.run_attempt, args.source_sha, args.release_slug)
    probe = _bound_probe(Path(args.availability), binding)
    timing = _timing_from_marker(Path(args.phase_marker), binding)
    report = {
        "schema": 1,
        **binding,
        "external_availability": (
            {"status": "unavailable", "reason": "missing_or_invalid"}
            if probe is None else {
                "status": "observed" if probe["samples"] else "unavailable",
                "probe_status": probe["status"],
                "started_at": probe["started_at"],
                "finished_at": probe.get("finished_at"),
                "samples": probe["samples"],
            }
        ),
        "release_phases": timing if timing is not None else {"status": "unavailable", "reason": "missing_or_invalid"},
    }
    _write_snapshot(Path(args.output), report)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    probe = subparsers.add_parser("probe")
    probe.add_argument("--output", required=True)
    probe.add_argument("--stop-file", required=True)
    probe.add_argument("--run-id", required=True)
    probe.add_argument("--run-attempt", required=True)
    probe.add_argument("--source-sha", required=True)
    probe.add_argument("--release-slug", required=True)
    collect_parser = subparsers.add_parser("collect")
    collect_parser.add_argument("--availability", required=True)
    collect_parser.add_argument("--phase-marker", required=True)
    collect_parser.add_argument("--output", required=True)
    collect_parser.add_argument("--run-id", required=True)
    collect_parser.add_argument("--run-attempt", required=True)
    collect_parser.add_argument("--source-sha", required=True)
    collect_parser.add_argument("--release-slug", required=True)
    args = parser.parse_args()
    if args.command == "probe":
        return run_probe(args)
    if args.command == "collect":
        return collect(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
