"""Read-only origin traffic comparison for an independently verified external run."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import gzip
import io
import json
import math
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import sys
import time


LOG_DIR = Path("/var/log/nginx")
LOG_NAME = "platform-access.log"
MAX_BYTES = 192 * 1024 * 1024
MAX_ROWS = 300_000
MAX_LINE = 16_384
MAX_SECONDS = 7200
NS = 1_000_000_000
COUNTERS = ("rx_bytes", "tx_bytes", "rx_drops", "tx_drops", "rx_errors", "tx_errors")


class Unavailable(Exception):
    """Only fixed reason codes may cross the command boundary."""


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise Unavailable(reason)


def _unique(items):
    result = dict(items)
    require(len(items) == len(result), "duplicate_field")
    return result


MEASURED = frozenset({"time", "host", "status", "bytes", "request_time"})
OPAQUE = frozenset({
    "request_id", "timeout_diagnostic_id", "cf_ray", "remote_addr", "method", "uri", "limit_conn_status",
    "upstream_connect_time", "upstream_header_time", "upstream_time", "upstream_status", "upstream_addr",
    "upstream_content_encoding", "upstream_transfer_encoding", "upstream_x_accel_buffering",
    "content_encoding", "transfer_encoding", "x_accel_buffering", "request_completion",
})
INTEGERS = frozenset({"connection", "connection_requests"})
KNOWN = MEASURED | OPAQUE | INTEGERS
SURROGATES = re.compile(r"[\ud800-\udfff]")


def _decode_access_row(line: bytes):
    # Invalid UTF-8 bytes survive only inside known, discarded flat string values.
    text = line.decode("utf-8", "surrogateescape")
    row = json.loads(text, object_pairs_hook=_unique)
    require(type(row) is dict and MEASURED <= row.keys() <= KNOWN, "log_shape")
    escaped = []
    for key, value in row.items():
        if key in OPAQUE:
            require(isinstance(value, str), "log_shape")
            if not value.isascii():
                escaped.extend(SURROGATES.findall(value))
        elif key in INTEGERS:
            require(type(value) is int and value >= 0, "log_shape")
    # JSON escape sequences must never introduce extra unpaired surrogates.
    require(escaped == SURROGATES.findall(text), "log_encoding")
    require(isinstance(row["host"], str) and re.fullmatch(r"[!-~]+", row["host"]), "log_shape")
    require(isinstance(row["time"], str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+-][0-9]{2}:[0-9]{2})",
        row["time"]), "log_time")
    require(type(row["status"]) is int and 100 <= row["status"] <= 599, "log_status")
    require(type(row["bytes"]) is int and 0 <= row["bytes"] <= 10**12, "log_bytes")
    require(type(row["request_time"]) in (int, float) and 0 <= row["request_time"] <= 86400, "log_duration")
    stamp = datetime.fromisoformat(row["time"])
    require(stamp.tzinfo is not None and not stamp.microsecond, "log_time")
    return {key: row[key] for key in MEASURED}


def utc(value: str) -> float:
    require(bool(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", value)), "utc")
    return datetime.fromisoformat(value).timestamp()


def windows(setup_start: str, phase_start: str, phase_end: str, cleanup_end: str, *, now: float):
    setup, start, end, cleanup = map(utc, (setup_start, phase_start, phase_end, cleanup_end))
    require(setup < start < end < cleanup, "window_order")
    # Nginx timestamps are whole completion seconds. Drop partial seconds and
    # one additional second at each edge for bounded clock and sample jitter.
    left, right = math.ceil(start) + 1, math.floor(end) - 1
    duration = right - left
    require(1 <= duration <= 900, "phase_duration")
    before_end = math.floor(setup) - 1
    after_start = math.ceil(cleanup) + 1
    require(after_start + duration - before_end + duration <= MAX_SECONDS, "window_span")
    require(now >= after_start + duration + 6, "await_log_flush")
    return {
        "before": (before_end - duration, before_end),
        "during": (left, right),
        "after": (after_start, after_start + duration),
    }


def _owners(directory: bool):
    return {0} if directory else {0, pwd.getpwnam("www-data").pw_uid}


def _safe_info(info, *, directory=False):
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    require(valid and info.st_uid in _owners(directory) and not info.st_mode & 0o022, "unsafe_log")
    return info


def _inventory(directory: int):
    files = {}
    for index in range(8):
        names = [LOG_NAME] if not index else [f"{LOG_NAME}.{index}", f"{LOG_NAME}.{index}.gz"]
        for name in names:
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            _safe_info(info)
            require(index not in files, "rotation_ambiguous")
            files[index] = (name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    require(bool(files) and list(files) == list(range(len(files))), "missing_log")
    return files


class _Snapshot(io.RawIOBase):
    """Expose exactly the initial file length, including to the gzip decoder."""

    def __init__(self, source, size, deadline):
        self.source, self.remaining, self.deadline = source, size, deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        require(time.monotonic() <= self.deadline, "log_budget")
        if not self.remaining:
            return 0
        count = self.source.readinto(memoryview(buffer)[: self.remaining])
        require(count > 0, "log_truncated")
        self.remaining -= count
        return count


def _access_rows(earliest: int):
    """Read the fixed snapshot with bounded compressed and expanded input."""
    directory = os.open(LOG_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        original = _safe_info(os.fstat(directory), directory=True)
        files = _inventory(directory)
        physical = total = count = 0
        deadline = time.monotonic() + 60
        for index, (name, device, inode, size, modified) in files.items():
            if index and modified < earliest * NS:
                continue
            physical += size
            require(physical <= MAX_BYTES, "log_size")
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(fd, "rb", buffering=0) as raw, io.BufferedReader(_Snapshot(raw, size, deadline)) as source:
                info = _safe_info(os.fstat(fd))
                require((info.st_dev, info.st_ino) == (device, inode) and info.st_size >= size, "log_changed")
                if index:
                    require(info.st_size == size and info.st_mtime_ns == modified and size > 0, "rotation_changed")
                stream = gzip.GzipFile(fileobj=source) if name.endswith(".gz") else source
                with stream:
                    while line := stream.readline(MAX_LINE + 1):
                        count += 1
                        total += len(line)
                        require(count <= MAX_ROWS and total <= MAX_BYTES and time.monotonic() <= deadline, "log_budget")
                        require(len(line) <= MAX_LINE and line.endswith(b"\n"), "log_line")
                        yield _decode_access_row(line)
                    require(time.monotonic() <= deadline, "log_budget")
        current = _inventory(directory)
        final = _safe_info(LOG_DIR.lstat(), directory=True)
        require(os.path.samestat(original, final), "log_changed")
        require(current[0][:3] == files[0][:3] and current[0][3] >= files[0][3], "log_changed")
        require(list(current.values())[1:] == list(files.values())[1:], "rotation_changed")
    finally:
        os.close(directory)


def site_traffic(bounds):
    totals = {
        key: {"requests": 0, "body_bytes": 0, "4xx": 0, "5xx": 0, "429": 0, "499": 0}
        for key in bounds
    }
    latencies = {key: [] for key in bounds}
    earlier = later = False
    for row in _access_rows(bounds["before"][0]):
        if row["host"] != "old-sparky.com":
            continue
        at = int(datetime.fromisoformat(row["time"]).timestamp())
        status, size, latency = row["status"], row["bytes"], row["request_time"]
        earlier |= at < bounds["before"][0]
        later |= at >= bounds["after"][1]
        for key, (start, end) in bounds.items():
            if start <= at < end:
                bucket = totals[key]
                bucket["requests"] += 1
                bucket["body_bytes"] += size
                if status >= 400:
                    bucket[f"{status // 100}xx"] += 1
                if status in (429, 499):
                    bucket[str(status)] += 1
                latencies[key].append(round(latency * 1000, 3))
                break
    require(earlier and later, "log_coverage")
    for key, (start, end) in bounds.items():
        bucket = totals[key]
        bucket["requests_per_second"] = round(bucket["requests"] / (end - start), 3)
        bucket["body_bytes_per_second"] = round(bucket["body_bytes"] / (end - start), 3)
        values = sorted(latencies[key])
        bucket["request_ms"] = {
            f"p{p}": values[math.ceil(p * len(values) / 100) - 1] if values else None
            for p in (50, 95, 99)
        }
    return totals


def _proc_lines(path: str):
    with open(path, "rb") as handle:
        raw = handle.read(65_537)
    require(len(raw) <= 65_536 and raw.endswith(b"\n"), "proc_budget")
    return raw.decode("ascii").splitlines()


def _snapshot():
    routes = []
    for line in _proc_lines("/proc/net/route")[1:]:
        fields = line.split()
        flags = int(fields[3], 16)
        if fields[1] == fields[7] == "00000000" and flags & 1 and not flags & 0x200:
            routes.append(fields[0])
    require(len(routes) == 1 and routes[0] != "lo", "ambiguous_default_route")
    interface = routes[0]
    samples = []
    for line in _proc_lines("/proc/net/dev")[2:]:
        name, counters = line.split(":", 1)
        if name.strip() == interface:
            values = [int(value) for value in counters.split()]
            require(len(values) == 16 and all(0 <= n < 2**64 for n in values), "counter_shape")
            samples.append([values[i] for i in (0, 8, 3, 11, 2, 10)])
    require(len(samples) == 1, "interface_missing")
    return (interface, socket.if_nametoindex(interface)), samples[0]


def _tick(timestamp: int) -> int:
    nearest = (timestamp + NS // 2) // NS
    require(abs(timestamp - nearest * NS) <= NS // 10, "sample_jitter")
    return nearest


def capture(seconds: int):
    """Capture only interface counter deltas. Keep device identity process-local."""
    require(1 <= seconds <= MAX_SECONDS, "sample_duration")
    now = time.time_ns()
    first = now // NS + 1
    deadline = time.monotonic_ns() + first * NS - now
    rows = []
    previous = None
    try:
        for i in range(seconds + 1):
            time.sleep(max(0, deadline + i * NS - time.monotonic_ns()) / NS)
            device, counters = _snapshot()
            stamp, mono = time.time_ns(), time.monotonic_ns()
            require(_tick(stamp) == first + i, "clock_step")
            if previous is not None:
                previous_device, previous_values, previous_stamp, previous_mono = previous
                require(previous_device == device, "interface_changed")
                changes = [value - old for value, old in zip(counters, previous_values)]
                require(min(changes) >= 0, "counter_reset")
                elapsed = mono - previous_mono
                require(abs(stamp - previous_stamp - elapsed) <= NS // 20, "clock_step")
                rows.append([previous_stamp, stamp, elapsed, *changes])
            previous = device, counters, stamp, mono
    except KeyboardInterrupt:
        pass
    require(bool(rows), "sample_missing")
    return {"schema": 1, "intervals": rows}


def interface_traffic(bounds, raw: bytes):
    require(len(raw) <= 2_000_000, "sample_size")
    data = json.loads(raw, object_pairs_hook=_unique)
    require(isinstance(data, dict) and set(data) == {"schema", "intervals"}, "sample_schema")
    rows = data["intervals"]
    require(type(data["schema"]) is int and data["schema"] == 1, "sample_schema")
    require(isinstance(rows, list) and 1 <= len(rows) <= MAX_SECONDS, "sample_size")
    intervals = {}
    previous = None
    for row in rows:
        require(isinstance(row, list) and len(row) == len(COUNTERS) + 3, "sample_shape")
        require(all(type(n) is int and 0 <= n < 2**64 for n in row), "sample_values")
        start, end, elapsed, *_ = row
        require(previous is None or start == previous, "sample_gap")
        require(_tick(end) == _tick(start) + 1 and abs(end - start - elapsed) <= NS // 20, "sample_clock")
        intervals[_tick(start)] = row
        previous = end
    output = {}
    for key, (start, end) in bounds.items():
        require(start in intervals and end - 1 in intervals, "sample_coverage")
        selected = [intervals[t] for t in range(start, end)]
        duration = sum(row[2] for row in selected) / NS
        counts = {name: sum(row[i] for row in selected) for i, name in enumerate(COUNTERS, 3)}
        output[key] = {
            **counts, "intervals": len(selected), "monotonic_seconds": round(duration, 6),
            "rx_bytes_per_second": round(counts["rx_bytes"] / duration, 3),
            "tx_bytes_per_second": round(counts["tx_bytes"] / duration, 3),
        }
    return output


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Unavailable("arguments")


def main(argv=None):
    parser = Parser(prog="platform_origin_traffic", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    sample = commands.add_parser("sample", allow_abbrev=False)
    sample.add_argument("--seconds", type=int, required=True)
    compare = commands.add_parser("compare", allow_abbrev=False)
    for flag in ("setup-start", "phase-start", "phase-end", "cleanup-end"):
        compare.add_argument(f"--{flag}", required=True)
    compare.add_argument("--network", action="store_true", help="read the private numeric sample on stdin")
    try:
        args = parser.parse_args(argv)
        if args.command == "sample":
            result = capture(args.seconds)
        else:
            bounds = windows(args.setup_start, args.phase_start, args.phase_end, args.cleanup_end, now=time.time())
            result = {"schema": 1, "authoritative": False, "windows_utc": {
                key: [datetime.fromtimestamp(t, UTC).isoformat() for t in pair] for key, pair in bounds.items()
            }}
            if args.network:
                require(stat.S_ISREG(os.fstat(sys.stdin.fileno()).st_mode), "sample_input")
                result["ipv4_default_interface"] = interface_traffic(bounds, sys.stdin.buffer.read(2_000_001))
            result["https_origin"] = site_traffic(bounds)
        print(json.dumps(result, allow_nan=False, separators=(",", ":")))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        # Never render an input, traceback, filename, device, request or exception message.
        reason = str(exc) if isinstance(exc, Unavailable) else "input_unavailable"
        print(json.dumps({"status": "unavailable", "reason": reason}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
