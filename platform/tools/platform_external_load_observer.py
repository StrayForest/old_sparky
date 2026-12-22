#!/usr/bin/env python3
"""Collect origin resource evidence while an external load is running."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from datetime import UTC, datetime
import fcntl
import json
import math
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import time
from pstats import Stats
from typing import Callable
from uuid import uuid4

from sqlalchemy import text

try:
    from platform_evidence_sanitizer import (
        finite_number,
        safe_backend,
        safe_error_class,
        safe_int,
        safe_query_category,
        safe_wait_state,
    )
except ModuleNotFoundError:  # Imported as ``tools.*`` by focused contract tests.
    from tools.platform_evidence_sanitizer import (
        finite_number,
        safe_backend,
        safe_error_class,
        safe_int,
        safe_query_category,
        safe_wait_state,
    )

try:
    from platform_production_qa import (
        SystemSampler,
        collect_api_journal_lines,
        collect_nginx_access_records,
        collect_web_journal_lines,
        iter_processes,
        process_label,
        load_env_file,
        summarize_ssr_observability,
        summarize_request_perf_logs,
    )
except ModuleNotFoundError:  # Imported as ``tools.*`` by focused contract tests.
    from tools.platform_production_qa import (
        SystemSampler,
        collect_api_journal_lines,
        collect_nginx_access_records,
        collect_web_journal_lines,
        iter_processes,
        process_label,
        load_env_file,
        summarize_ssr_observability,
        summarize_request_perf_logs,
    )
from python_packages.platform_infra.db import session_factory


TIMEOUT_DIAGNOSTIC_ID_RE = re.compile(r"^tdiag-[0-9]{1,32}-[0-9]{5}$")
FIXTURE_MARKER_RE = re.compile(r"^preprod[0-9]{12}[0-9a-f]{4}$")
EXTERNAL_RUN_ID_RE = re.compile(r"^[1-9][0-9]{0,31}$")
SOURCE_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
OBSERVER_PROGRESS_NAME = "observer-progress.json"
OBSERVER_PROGRESS_MAX_BYTES = 16 * 1024
OBSERVER_PROGRESS_MAX_ELAPSED_MS = 16_200_000
OBSERVER_PROGRESS_PHASES = (
    "fixture_setup_requested",
    "observer_startup",
    "observer_env_load",
    "observer_db_before",
    "sampler_start",
    "sampling",
    "stop_marker_seen",
    "sampler_stop",
    "post_stop_grace",
    "observer_db_after",
    "observer_explain",
    "observer_journal_collect",
    "observer_nginx_collect",
    "observer_summary_write",
    "observer_reaped",
    "export_summary",
    "supervisor_exit",
)
OBSERVER_PROGRESS_PHASE_INDEX = {
    value: index for index, value in enumerate(OBSERVER_PROGRESS_PHASES)
}
OBSERVER_PROGRESS_KEYS = frozenset(
    {
        "schema",
        "source_sha",
        "run_id",
        "run_attempt",
        "profile_id",
        "sequence",
        "started_monotonic_ms",
        "elapsed_ms",
        "phase",
        "stop_marker_seen",
        "observer_exit_code",
        "observer_command_reaped",
        "observer_output_closed",
        "authoritative",
        "dispatchable",
        "final_credit",
    }
)
CPROFILE_NAME_RE = re.compile(
    r"^ready-vote-cprofile-(?P<pid>[0-9]+)-(?P<start_time_ticks>[1-9][0-9]*)\.pstats$"
)
API_SERVICE_USER = "oldsparky-api"
ProcessReader = Callable[[int], dict[str, object] | None]


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def expected_api_uid() -> int | None:
    """Resolve the API service UID from the local account database."""

    try:
        uid = int(pwd.getpwnam(API_SERVICE_USER).pw_uid)
    except (KeyError, TypeError, ValueError, OSError):
        return None
    return uid if uid > 0 else None


def _process_uid(process: dict[str, object]) -> int | None:
    for key in ("uid", "euid", "real_uid"):
        value = process.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    pid = _positive_int(process.get("pid"))
    if pid is None:
        return None
    try:
        status = (Path("/proc") / str(pid) / "status").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    for line in status.splitlines():
        if not line.startswith("Uid:"):
            continue
        columns = line.split()
        if len(columns) < 2:
            return None
        try:
            return int(columns[1])
        except ValueError:
            return None
    return None


def _is_api_gunicorn_process(process: dict[str, object]) -> bool:
    cmdline = str(process.get("cmdline") or "").lower()
    return (
        process_label(process) == "deadlock-api"
        and "gunicorn" in cmdline
        and "apps.platform_api.app.main:app" in cmdline
    )


def _process_identity(
    process: dict[str, object],
    *,
    expected_uid: int,
    master: dict[str, object],
) -> dict[str, object] | None:
    pid = _positive_int(process.get("pid"))
    ppid = _positive_int(process.get("ppid"))
    start_time_ticks = _positive_int(process.get("start_time_ticks"))
    master_pid = _positive_int(master.get("pid"))
    master_start_time_ticks = _positive_int(master.get("start_time_ticks"))
    process_uid = _process_uid(process)
    master_uid = _process_uid(master)
    if None in (
        pid,
        ppid,
        start_time_ticks,
        master_pid,
        master_start_time_ticks,
        process_uid,
        master_uid,
    ):
        return None
    if process_uid != expected_uid or master_uid != expected_uid:
        return None
    state = str(process.get("state") or "").lower()
    if state in {"z", "x"}:
        return None
    return {
        "pid": pid,
        "uid": process_uid,
        "ppid": ppid,
        "start_time_ticks": start_time_ticks,
        "master_pid": master_pid,
        "master_uid": master_uid,
        "master_start_time_ticks": master_start_time_ticks,
        "cmdline": str(process.get("cmdline") or ""),
        "comm": str(process.get("comm") or ""),
    }


def api_worker_identities(
    processes: list[dict[str, object]] | None = None,
    *,
    expected_uid: int | None = None,
) -> dict[int, dict[str, object]]:
    """Select direct Gunicorn API workers and bind them to their master.

    ``process_label`` deliberately groups the Gunicorn master and workers as
    ``deadlock-api`` for resource accounting.  Profiling signals need a
    narrower identity: one API worker must be a direct child of the one
    unambiguous API master in this snapshot, with a stable UID and procfs
    start-time identity.  Ambiguous masters fail closed.
    """

    records = list(iter_processes() if processes is None else processes)
    uid = expected_api_uid() if expected_uid is None else expected_uid
    if uid is None or isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
        return {}
    candidates = [
        process
        for process in records
        if isinstance(process, dict)
        and _is_api_gunicorn_process(process)
        and _process_uid(process) == uid
        and _positive_int(process.get("pid")) is not None
        and _positive_int(process.get("ppid")) is not None
        and _positive_int(process.get("start_time_ticks")) is not None
    ]
    by_pid = {
        int(process["pid"]): process
        for process in candidates
        if isinstance(process.get("pid"), int) and not isinstance(process.get("pid"), bool)
    }
    if not by_pid:
        return {}
    roots = [
        process
        for process in candidates
        if int(process["ppid"]) not in by_pid
    ]
    # Ignore an isolated foreign/stale API-shaped process, but refuse to pick
    # between two complete Gunicorn trees.  The latter commonly occurs during
    # a restart and must never result in a signal to the wrong generation.
    roots_with_children = [
        root
        for root in roots
        if any(int(process["ppid"]) == int(root["pid"]) for process in candidates)
    ]
    if len(roots_with_children) != 1:
        return {}
    master = roots_with_children[0]
    master_state = str(master.get("state") or "").lower()
    if master_state in {"z", "x"}:
        return {}
    master_pid = int(master["pid"])
    workers: dict[int, dict[str, object]] = {}
    for process in candidates:
        pid = int(process["pid"])
        if pid == master_pid or int(process["ppid"]) != master_pid:
            continue
        identity = _process_identity(
            process,
            expected_uid=uid,
            master=master,
        )
        if identity is not None:
            workers[pid] = identity
    return workers


def _read_proc_record(pid: int) -> dict[str, object] | None:
    """Read one live process identity without trusting a stale PID listing."""

    if pid <= 0:
        return None
    proc_path = Path("/proc") / str(pid)
    try:
        raw_stat = (proc_path / "stat").read_text(encoding="utf-8")
        comm_end = raw_stat.rfind(")")
        columns = raw_stat[comm_end + 2 :].split()
        if comm_end < 0 or len(columns) < 20:
            return None
        state = columns[0]
        ppid = int(columns[1])
        start_time_ticks = int(columns[19])
        comm = (proc_path / "comm").read_text(encoding="utf-8").strip()
        cmdline = (proc_path / "cmdline").read_bytes().replace(b"\x00", b" ").decode(
            "utf-8", errors="replace"
        )
        uid = None
        for line in (proc_path / "status").read_text(encoding="utf-8").splitlines():
            if line.startswith("Uid:"):
                values = line.split()
                if len(values) >= 2:
                    uid = int(values[1])
                break
        if uid is None:
            return None
    except (OSError, UnicodeError, ValueError):
        return None
    return {
        "pid": pid,
        "ppid": ppid,
        "uid": uid,
        "state": state,
        "comm": comm,
        "cmdline": cmdline,
        "start_time_ticks": start_time_ticks,
    }


def _live_identity_matches(
    identity: dict[str, object],
    *,
    expected_uid: int,
    process_reader: ProcessReader | None = None,
) -> bool | None:
    process_reader = _read_proc_record if process_reader is None else process_reader
    pid = _positive_int(identity.get("pid"))
    if pid is None:
        return False
    process = process_reader(pid)
    if process is None:
        # A missing proc entry means the process exited between snapshots; it
        # is not safe to signal a possibly reused PID.
        return False
    for key in ("pid", "uid", "ppid", "start_time_ticks", "cmdline"):
        if process.get(key) != identity.get(key):
            return False
    if process.get("uid") != expected_uid or str(process.get("state") or "").lower() in {"z", "x"}:
        return False
    master_pid = _positive_int(identity.get("master_pid"))
    master_start = _positive_int(identity.get("master_start_time_ticks"))
    if master_pid is None or master_start is None or int(process["ppid"]) != master_pid:
        return False
    master = process_reader(master_pid)
    if master is None:
        return False
    if (
        master.get("uid") != expected_uid
        or master.get("start_time_ticks") != master_start
        or not _is_api_gunicorn_process(master)
        or str(master.get("state") or "").lower() in {"z", "x"}
    ):
        return False
    # The selected parent is the master/arbiter, not another worker.  A
    # second API-shaped process above it indicates an ambiguous/restarting
    # tree, so refuse the signal.
    grandparent_pid = _positive_int(master.get("ppid"))
    if grandparent_pid is not None:
        grandparent = process_reader(grandparent_pid)
        if grandparent is not None and _is_api_gunicorn_process(grandparent):
            return False
    return True


def _send_identity_signal(
    identity: dict[str, object],
    signum: signal.Signals,
    *,
    expected_uid: int,
    process_reader: ProcessReader | None = None,
) -> tuple[bool, str]:
    """Signal one identity through pidfd, never through a numeric PID."""

    pid = _positive_int(identity.get("pid"))
    if pid is None:
        return False, "invalid_pid"
    process_reader = _read_proc_record if process_reader is None else process_reader
    live_match = _live_identity_matches(
        identity,
        expected_uid=expected_uid,
        process_reader=process_reader,
    )
    if live_match is not True:
        return False, "identity_mismatch"
    pidfd_open = getattr(os, "pidfd_open", None)
    pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
    if not callable(pidfd_open) or not callable(pidfd_send_signal):
        return False, "pidfd_unavailable"
    try:
        pidfd = pidfd_open(pid, 0)
    except (OSError, ValueError):
        return False, "pidfd_open_failed"
    try:
        # Bind the descriptor before the final procfs comparison. Even if the
        # numeric PID is reused after this point, pidfd targets the original
        # process or fails without signalling the replacement.
        if _live_identity_matches(
            identity,
            expected_uid=expected_uid,
            process_reader=process_reader,
        ) is not True:
            return False, "identity_mismatch"
        pidfd_send_signal(pidfd, signum)
        return True, "pidfd"
    except (OSError, ValueError):
        return False, "pidfd_send_failed"
    finally:
        try:
            os.close(pidfd)
        except OSError:
            pass


def _signal_api_workers_detailed(
    signum: signal.Signals,
    *,
    processes: list[dict[str, object]] | None = None,
    expected_uid: int | None = None,
    armed_identities: dict[int, dict[str, object]] | None = None,
    armed_workers: dict[int, dict[str, object]] | None = None,
    process_reader: ProcessReader | None = None,
) -> tuple[list[int], Counter[str], str | None]:
    process_reader = _read_proc_record if process_reader is None else process_reader
    if armed_identities is not None and armed_workers is not None:
        raise ValueError("provide only one armed worker identity mapping")
    armed = armed_identities if armed_identities is not None else armed_workers
    uid = expected_api_uid() if expected_uid is None else expected_uid
    if uid is None:
        # There is no safe identity basis for a request in this case.  A
        # previously armed mapping still represents concrete requested
        # workers, so account for each one as a bounded rejection.  With no
        # mapping there were no candidates to reject; retain availability as
        # a diagnostic rather than inventing a worker rejection.
        if armed:
            return [], Counter({"uid_unavailable": len(armed)}), None
        return [], Counter(), "uid_unavailable"
    current = api_worker_identities(processes, expected_uid=uid)
    reasons: Counter[str] = Counter()
    if armed is not None:
        live_identities = current
        current = {}
        for pid, expected_identity in armed.items():
            live_identity = live_identities.get(pid)
            if live_identity is None:
                reasons["worker_missing"] += 1
            elif live_identity != expected_identity:
                reasons["identity_mismatch"] += 1
            else:
                current[pid] = live_identity
    signalled: list[int] = []
    for pid, identity in sorted(current.items()):
        delivered, reason = _send_identity_signal(
            identity,
            signum,
            expected_uid=uid,
            process_reader=process_reader,
        )
        if delivered:
            signalled.append(pid)
        else:
            reasons[reason] += 1
    return signalled, reasons, None


def signal_api_workers(
    signum: signal.Signals,
    *,
    processes: list[dict[str, object]] | None = None,
    expected_uid: int | None = None,
    armed_identities: dict[int, dict[str, object]] | None = None,
    armed_workers: dict[int, dict[str, object]] | None = None,
    process_reader: ProcessReader | None = None,
) -> list[int]:
    """Signal only direct API workers with an optional exact armed identity."""
    signalled, _reasons, _availability_reason = _signal_api_workers_detailed(
        signum,
        processes=processes,
        expected_uid=expected_uid,
        armed_identities=armed_identities,
        armed_workers=armed_workers,
        process_reader=process_reader,
    )
    return signalled


def _unique_progress_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate progress key")
        result[key] = value
    return result


def _validate_progress_context(
    *, source_sha: str, run_id: str, run_attempt: str, profile_id: str
) -> None:
    if (
        SOURCE_SHA_RE.fullmatch(source_sha) is None
        or EXTERNAL_RUN_ID_RE.fullmatch(run_id) is None
        or EXTERNAL_RUN_ID_RE.fullmatch(run_attempt) is None
        or profile_id not in ("external-vote", "tournament-lifecycle-10k-v1")
        or (profile_id == "tournament-lifecycle-10k-v1" and len(run_attempt) > 9)
    ):
        raise ValueError("observer progress binding is invalid")


def _validate_progress_payload(
    payload: object,
    *,
    source_sha: str,
    run_id: str,
    run_attempt: str,
    profile_id: str,
) -> dict[str, object]:
    if not isinstance(payload, dict) or set(payload) != OBSERVER_PROGRESS_KEYS:
        raise ValueError("observer progress schema is invalid")
    if (
        type(payload.get("schema")) is not int
        or payload["schema"] != 1
        or payload.get("source_sha") != source_sha
        or payload.get("run_id") != run_id
        or payload.get("run_attempt") != run_attempt
        or payload.get("profile_id") != profile_id
        or type(payload.get("sequence")) is not int
        or not 1 <= payload["sequence"] <= 1_000_000
        or type(payload.get("started_monotonic_ms")) is not int
        or not 0 <= payload["started_monotonic_ms"] <= 9_223_372_036_854_775_807
        or type(payload.get("elapsed_ms")) is not int
        or not 0 <= payload["elapsed_ms"] <= OBSERVER_PROGRESS_MAX_ELAPSED_MS
        or payload.get("phase") not in OBSERVER_PROGRESS_PHASE_INDEX
        or type(payload.get("stop_marker_seen")) is not bool
        or type(payload.get("observer_command_reaped")) is not bool
        or type(payload.get("observer_output_closed")) is not bool
        or payload.get("authoritative") is not False
        or payload.get("dispatchable") is not False
        or payload.get("final_credit") is not False
    ):
        raise ValueError("observer progress binding or values are invalid")
    if payload["phase"] == "stop_marker_seen" and payload["stop_marker_seen"] is not True:
        raise ValueError("observer stop-marker phase is invalid")
    if (
        OBSERVER_PROGRESS_PHASE_INDEX[str(payload["phase"])]
        < OBSERVER_PROGRESS_PHASE_INDEX["stop_marker_seen"]
        and payload["stop_marker_seen"] is True
    ):
        raise ValueError("observer stop-marker state is premature")
    exit_code = payload.get("observer_exit_code")
    if exit_code is not None and (
        type(exit_code) is not int or not 0 <= exit_code <= 255
    ):
        raise ValueError("observer progress exit code is invalid")
    if payload["phase"] == "observer_reaped":
        if (
            exit_code is None
            or payload["observer_command_reaped"] is not True
            or payload["observer_output_closed"] is not True
        ):
            raise ValueError("observer reap receipt is incomplete")
    elif (
        exit_code is not None
        or payload["observer_command_reaped"] is not False
        or payload["observer_output_closed"] is not False
    ):
        raise ValueError("observer reap fields appeared before wait completion")
    return payload


class ObserverProgressReceipt:
    """Write a bounded, private, source-bound observer phase receipt."""

    def __init__(
        self,
        path: Path,
        *,
        source_sha: str,
        run_id: str,
        run_attempt: str,
        profile_id: str = "external-vote",
    ) -> None:
        _validate_progress_context(
            source_sha=source_sha,
            run_id=run_id,
            run_attempt=run_attempt,
            profile_id=profile_id,
        )
        if path.name != OBSERVER_PROGRESS_NAME:
            raise ValueError("observer progress path is invalid")
        self.path = path
        self.source_sha = source_sha
        self.run_id = run_id
        self.run_attempt = run_attempt
        self.profile_id = profile_id

    def _read(self, directory_fd: int) -> tuple[dict[str, object] | None, tuple[int, int] | None]:
        try:
            descriptor = os.open(
                OBSERVER_PROGRESS_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                dir_fd=directory_fd,
            )
        except FileNotFoundError:
            return None, None
        try:
            before = os.fstat(descriptor)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.geteuid()
                or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600
                or before.st_size > OBSERVER_PROGRESS_MAX_BYTES
            ):
                raise ValueError("observer progress file metadata is invalid")
            raw = bytearray()
            while len(raw) <= OBSERVER_PROGRESS_MAX_BYTES:
                chunk = os.read(
                    descriptor,
                    min(4096, OBSERVER_PROGRESS_MAX_BYTES + 1 - len(raw)),
                )
                if not chunk:
                    break
                raw.extend(chunk)
            after = os.fstat(descriptor)
            path_after = os.stat(
                OBSERVER_PROGRESS_NAME,
                dir_fd=directory_fd,
                follow_symlinks=False,
            )
            identity_before = (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            identity_after = (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            )
            if (
                len(raw) > OBSERVER_PROGRESS_MAX_BYTES
                or identity_before != identity_after
                or (path_after.st_dev, path_after.st_ino)
                != (before.st_dev, before.st_ino)
            ):
                raise ValueError("observer progress changed while reading")
        finally:
            os.close(descriptor)
        try:
            payload = json.loads(
                raw.decode("ascii"), object_pairs_hook=_unique_progress_pairs
            )
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("observer progress JSON is invalid") from exc
        _validate_progress_payload(
            payload,
            source_sha=self.source_sha,
            run_id=self.run_id,
            run_attempt=self.run_attempt,
            profile_id=self.profile_id,
        )
        return payload, (before.st_dev, before.st_ino)

    def emit(
        self,
        phase: str,
        *,
        stop_marker_seen: bool,
        observer_exit_code: int | None = None,
        observer_command_reaped: bool = False,
        observer_output_closed: bool = False,
    ) -> None:
        if phase not in OBSERVER_PROGRESS_PHASE_INDEX or type(stop_marker_seen) is not bool:
            raise ValueError("observer progress phase is invalid")
        directory = self.path.parent
        parent_before = directory.lstat()
        if (
            not stat.S_ISDIR(parent_before.st_mode)
            or parent_before.st_uid != os.geteuid()
            or stat.S_IMODE(parent_before.st_mode) & 0o077
        ):
            raise ValueError("observer progress directory is unsafe")
        directory_fd = os.open(
            directory,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW,
        )
        temporary_name = f".observer-progress-{os.getpid()}-{uuid4().hex}.tmp"
        temporary_fd: int | None = None
        directory_locked = False
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
            directory_locked = True
            opened_parent = os.fstat(directory_fd)
            if (opened_parent.st_dev, opened_parent.st_ino) != (
                parent_before.st_dev,
                parent_before.st_ino,
            ):
                raise ValueError("observer progress directory changed")
            previous, previous_identity = self._read(directory_fd)
            now_monotonic_ms = time.monotonic_ns() // 1_000_000
            if previous is None:
                sequence = 1
                started_monotonic_ms = now_monotonic_ms
                elapsed_ms = 0
            else:
                if OBSERVER_PROGRESS_PHASE_INDEX[phase] < OBSERVER_PROGRESS_PHASE_INDEX[str(previous["phase"])]:
                    raise ValueError("observer progress phase regressed")
                if previous["stop_marker_seen"] is True and not stop_marker_seen:
                    raise ValueError("observer progress stop marker regressed")
                sequence = int(previous["sequence"]) + 1
                started_monotonic_ms = int(previous["started_monotonic_ms"])
                elapsed_ms = max(
                    int(previous["elapsed_ms"]),
                    now_monotonic_ms - started_monotonic_ms,
                )
            if sequence > 1_000_000 or elapsed_ms > OBSERVER_PROGRESS_MAX_ELAPSED_MS:
                raise ValueError("observer progress exceeded its fixed bound")
            if phase == "observer_reaped":
                if (
                    type(observer_exit_code) is not int
                    or not 0 <= observer_exit_code <= 255
                    or observer_command_reaped is not True
                    or observer_output_closed is not True
                ):
                    raise ValueError("observer reap state is incomplete")
            elif (
                observer_exit_code is not None
                or observer_command_reaped is not False
                or observer_output_closed is not False
            ):
                raise ValueError("observer reap state is premature")
            payload: dict[str, object] = {
                "schema": 1,
                "source_sha": self.source_sha,
                "run_id": self.run_id,
                "run_attempt": self.run_attempt,
                "profile_id": self.profile_id,
                "sequence": sequence,
                "started_monotonic_ms": started_monotonic_ms,
                "elapsed_ms": elapsed_ms,
                "phase": phase,
                "stop_marker_seen": stop_marker_seen,
                "observer_exit_code": observer_exit_code,
                "observer_command_reaped": observer_command_reaped,
                "observer_output_closed": observer_output_closed,
                "authoritative": False,
                "dispatchable": False,
                "final_credit": False,
            }
            _validate_progress_payload(
                payload,
                source_sha=self.source_sha,
                run_id=self.run_id,
                run_attempt=self.run_attempt,
                profile_id=self.profile_id,
            )
            encoded = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("ascii") + b"\n"
            if len(encoded) > OBSERVER_PROGRESS_MAX_BYTES:
                raise ValueError("observer progress exceeds its size bound")
            temporary_fd = os.open(
                temporary_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=directory_fd,
            )
            os.fchmod(temporary_fd, 0o600)
            view = memoryview(encoded)
            while view:
                written = os.write(temporary_fd, view)
                if written <= 0:
                    raise OSError("observer progress write was incomplete")
                view = view[written:]
            os.fsync(temporary_fd)
            temporary_metadata = os.fstat(temporary_fd)
            if (
                not stat.S_ISREG(temporary_metadata.st_mode)
                or temporary_metadata.st_uid != os.geteuid()
                or temporary_metadata.st_nlink != 1
                or stat.S_IMODE(temporary_metadata.st_mode) != 0o600
                or temporary_metadata.st_size != len(encoded)
            ):
                raise ValueError("observer progress temporary metadata is invalid")
            current, current_identity = self._read(directory_fd)
            if previous is None:
                if current is not None:
                    raise ValueError("observer progress appeared during write")
            elif current is None or current_identity != previous_identity or current != previous:
                raise ValueError("observer progress changed during write")
            os.replace(
                temporary_name,
                OBSERVER_PROGRESS_NAME,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
            os.fsync(directory_fd)
            final, _identity = self._read(directory_fd)
            if final != payload:
                raise ValueError("observer progress replacement did not persist")
        finally:
            if temporary_fd is not None:
                os.close(temporary_fd)
            try:
                os.unlink(temporary_name, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
            if directory_locked:
                fcntl.flock(directory_fd, fcntl.LOCK_UN)
            os.close(directory_fd)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Observe one external load window on the origin.")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--stop-file", type=Path)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--max-runtime", type=float, default=9_000.0)
    parser.add_argument("--diagnostic-id-file", type=Path)
    parser.add_argument("--fixture-marker")
    parser.add_argument("--external-run-id")
    parser.add_argument("--run-attempt")
    parser.add_argument("--source-sha")
    parser.add_argument("--profile-id", default="external-vote")
    parser.add_argument("--progress-path", type=Path)
    parser.add_argument("--record-progress-phase", choices=OBSERVER_PROGRESS_PHASES)
    parser.add_argument("--stop-marker-seen", choices=("true", "false"), default="false")
    parser.add_argument("--observer-exit-code", type=int)
    return parser.parse_args()


def _record_progress_from_args(args: argparse.Namespace) -> int | None:
    if args.record_progress_phase is None:
        return None
    if (
        args.progress_path is None
        or args.source_sha is None
        or args.external_run_id is None
        or args.run_attempt is None
        or args.env_file is not None
        or args.output is not None
        or args.stop_file is not None
        or args.diagnostic_id_file is not None
        or args.fixture_marker is not None
    ):
        raise ValueError("observer progress command arguments are invalid")
    if os.geteuid() != 0:
        raise RuntimeError("observer progress writer must run as root")
    stop_marker_seen = args.stop_marker_seen == "true"
    observer_reaped = args.record_progress_phase == "observer_reaped"
    ObserverProgressReceipt(
        args.progress_path,
        source_sha=args.source_sha,
        run_id=args.external_run_id,
        run_attempt=args.run_attempt,
        profile_id=args.profile_id,
    ).emit(
        args.record_progress_phase,
        stop_marker_seen=stop_marker_seen,
        observer_exit_code=args.observer_exit_code,
        observer_command_reaped=observer_reaped,
        observer_output_closed=observer_reaped,
    )
    return 0


def load_timeout_diagnostic_ids(path: Path | None) -> set[str] | None:
    if path is None:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return set()
    if not isinstance(payload, list) or len(payload) > 20_000:
        return set()
    return {
        value
        for value in payload
        if isinstance(value, str) and TIMEOUT_DIAGNOSTIC_ID_RE.fullmatch(value)
    }


def profile_artifact_snapshot(output_dir: Path | None) -> dict[str, tuple[int, int, int, int]]:
    """Capture bounded metadata without retaining profile paths or contents."""

    if output_dir is None or not output_dir.is_dir():
        return {}
    snapshot: dict[str, tuple[int, int, int, int]] = {}
    for path in output_dir.glob("ready-vote-cprofile-*.pstats"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            metadata = path.stat()
        except OSError:
            continue
        snapshot[path.name] = (
            int(metadata.st_dev),
            int(metadata.st_ino),
            int(metadata.st_size),
            int(metadata.st_mtime_ns),
        )
    return snapshot


def cpu_profile_summary(
    output_dir: Path | None,
    *,
    armed_pids: list[int] | tuple[int, ...] = (),
    armed_identities: dict[int, dict[str, object]] | None = None,
    baseline_artifacts: dict[str, tuple[int, int, int, int]] | None = None,
) -> dict[str, object]:
    if output_dir is None or not output_dir.is_dir():
        return {"enabled": False, "profiles": []}
    allowed_pids = {int(pid) for pid in armed_pids}
    expected_start_times: dict[int, int] = {}
    if armed_identities is not None:
        allowed_pids = set()
        for raw_pid, identity in armed_identities.items():
            pid = _positive_int(raw_pid)
            start_time_ticks = _positive_int(identity.get("start_time_ticks"))
            if pid is not None and start_time_ticks is not None:
                allowed_pids.add(pid)
                expected_start_times[pid] = start_time_ticks
    profiles: list[dict[str, object]] = []
    all_profile_paths = sorted(output_dir.glob("ready-vote-cprofile-*.pstats"))
    bound_profile_paths: list[Path] = []
    unbound_profile_count = 0
    stale_profile_count = 0
    invalid_profile_count = 0
    for path in all_profile_paths:
        if path.is_symlink() or not path.is_file():
            unbound_profile_count += 1
            continue
        match = CPROFILE_NAME_RE.fullmatch(path.name)
        if match is None:
            unbound_profile_count += 1
            continue
        pid = int(match.group("pid"))
        start_time_ticks = int(match.group("start_time_ticks"))
        # An exact worker generation is mandatory. The legacy armed_pids-only
        # argument is retained for callers during the schema transition, but
        # cannot authorize a profile by itself.
        if (
            pid not in allowed_pids
            or pid not in expected_start_times
            or expected_start_times[pid] != start_time_ticks
        ):
            unbound_profile_count += 1
            continue
        if baseline_artifacts is not None:
            try:
                metadata = path.stat()
            except OSError:
                continue
            current_metadata = (
                int(metadata.st_dev),
                int(metadata.st_ino),
                int(metadata.st_size),
                int(metadata.st_mtime_ns),
            )
            if baseline_artifacts.get(path.name) == current_metadata:
                stale_profile_count += 1
                continue
        bound_profile_paths.append(path)
    # Keep the forensic report bounded, but never delete from the shared
    # caller-owned directory.  PID binding prevents a concurrent/old worker's
    # profile from being attributed to this observer window.
    profile_paths = bound_profile_paths[:32]
    for path in profile_paths:
        try:
            stats = Stats(str(path))
        # pstats/marshal reports truncated streams as EOFError, invalid marshal
        # bytes as ValueError, and a valid marshal payload with the wrong
        # shape can surface as AttributeError or TypeError.  These are the
        # bounded parser failures that must not invalidate other evidence.
        except (AttributeError, EOFError, OSError, TypeError, ValueError):
            invalid_profile_count += 1
            continue
        functions: list[dict[str, object]] = []
        for (_filename, line, name), (primitive_calls, total_calls, self_time, cumulative_time, _callers) in sorted(
            stats.stats.items(),
            key=lambda item: item[1][3],
            reverse=True,
        )[:100]:
            functions.append(
                {
                    # Source filenames can contain the checkout/home path.
                    # Function names and numeric line/call metrics are enough
                    # to identify a hot profile frame without that path.
                    "function": (
                        str(name)
                        if re.fullmatch(r"[A-Za-z0-9_.<>-]{1,128}", str(name))
                        else "other"
                    ),
                    "line": int(line) if isinstance(line, int) and line >= 0 else 0,
                    "primitive_calls": int(primitive_calls),
                    "calls": int(total_calls),
                    "self_seconds": round(float(self_time), 6),
                    "cumulative_seconds": round(float(cumulative_time), 6),
                }
            )
        profiles.append({"profile_available": True, "functions": functions})
    return {
        "enabled": True,
        "profiles": profiles,
        # Compatibility fields from the schema-1 observer summary. Retention
        # is deliberately owned by the caller/host maintenance job.
        "cleaned_files": 0,
        "cleanup_ok": True,
        "retention": {
            "mode": "caller_owned_armed_identity_changed_bounded_summary",
            "max_profiles": 32,
            "available_profiles": len(all_profile_paths),
            "bound_profiles": len(bound_profile_paths),
            "summarized_profiles": len(profile_paths),
            "ignored_unbound_profiles": unbound_profile_count,
            "ignored_stale_profiles": stale_profile_count,
            "invalid_profiles": invalid_profile_count,
            "truncated_profiles": max(0, len(bound_profile_paths) - len(profile_paths)),
            "armed_pids": sorted(allowed_pids),
            "artifacts_preserved": True,
        },
    }


def _signal_delivery_summary(
    delivered: list[int],
    reasons: Counter[str],
    *,
    requested: int,
    availability_reason: str | None = None,
) -> dict[str, object]:
    """Expose only bounded signal outcome facts; identities stay private."""

    bounded_requested = max(0, int(requested))
    bounded_delivered = min(len(delivered), bounded_requested)
    reasons = Counter(reasons)
    bounded_rejected = sum(reasons.values())
    rejection_capacity = max(0, bounded_requested - bounded_delivered)
    if bounded_rejected > rejection_capacity:
        # Keep the public accounting invariant even if a caller supplies
        # duplicate or otherwise over-counted rejection reasons.
        bounded_rejected = rejection_capacity
        limited_reasons: Counter[str] = Counter()
        remaining = rejection_capacity
        for reason, count in sorted(reasons.items()):
            kept = min(max(0, int(count)), remaining)
            if kept:
                limited_reasons[reason] = kept
                remaining -= kept
            if remaining == 0:
                break
        reasons = limited_reasons
    # Every worker selected for a signal must be accounted for, even if a
    # future caller introduces a new pre-delivery rejection path.
    unaccounted = max(0, bounded_requested - bounded_delivered - bounded_rejected)
    if unaccounted:
        rejection_reason = (
            availability_reason
            if availability_reason == "uid_unavailable"
            else "worker_missing"
        )
        reasons[rejection_reason] += unaccounted
        bounded_rejected += unaccounted

    summary: dict[str, object] = {
        "requested_count": bounded_requested,
        "delivered_count": bounded_delivered,
        "rejected_count": bounded_rejected,
        "rejection_reasons": dict(sorted(reasons.items())),
        "pidfd_api_available": callable(getattr(os, "pidfd_open", None))
        and callable(getattr(signal, "pidfd_send_signal", None)),
    }
    if availability_reason is not None and not unaccounted:
        summary["availability_reason"] = availability_reason
    return summary


async def postgres_statement_snapshot() -> dict[str, object]:
    """Read cumulative statement counters without resetting shared statistics."""

    try:
        async with session_factory()() as db_session:
            rows = (
                await db_session.execute(
                    text(
                        """
                        WITH statement_rows AS (
                            SELECT
                                queryid,
                                SUM(calls)::bigint AS calls,
                                SUM(total_exec_time)::double precision AS total_exec_ms,
                                SUM(rows)::bigint AS rows,
                                SUM(shared_blks_hit)::bigint AS shared_blks_hit,
                                SUM(shared_blks_read)::bigint AS shared_blks_read,
                                SUM(temp_blks_written)::bigint AS temp_blks_written
                            FROM pg_stat_statements
                            WHERE dbid = (
                                SELECT oid FROM pg_database WHERE datname = current_database()
                            )
                            GROUP BY queryid
                        ), ranked_rows AS (
                            SELECT
                                *,
                                COUNT(*) OVER () AS total_rows,
                                COUNT(*) FILTER (WHERE queryid IS NULL) OVER ()
                                    AS unknown_identity_groups
                            FROM statement_rows
                            ORDER BY total_exec_ms DESC NULLS LAST
                            LIMIT 501
                        )
                        SELECT
                            ranked_rows.queryid::text AS queryid,
                            ranked_rows.calls,
                            ranked_rows.total_exec_ms,
                            CASE WHEN ranked_rows.calls > 0
                                THEN ranked_rows.total_exec_ms / ranked_rows.calls
                                ELSE 0
                            END AS mean_exec_ms,
                            ranked_rows.rows,
                            ranked_rows.shared_blks_hit,
                            ranked_rows.shared_blks_read,
                            ranked_rows.temp_blks_written,
                            ranked_rows.total_rows,
                            ranked_rows.unknown_identity_groups,
                            pg_stat_statements_info.stats_reset::text AS stats_reset,
                            pg_stat_statements_info.dealloc::bigint AS dealloc
                        FROM pg_stat_statements_info
                        LEFT JOIN ranked_rows ON TRUE
                        ORDER BY ranked_rows.total_exec_ms DESC NULLS LAST
                        """
                    )
                )
            ).mappings().all()
        selected: list[dict[str, object]] = []
        total_rows = 0
        unknown_identity_groups = 0
        stats_reset = None
        dealloc = None
        for row in rows:
            if row.get("stats_reset") is not None:
                stats_reset = str(row["stats_reset"])
            if row.get("dealloc") is not None:
                dealloc = int(row["dealloc"])
            if row.get("total_rows") is not None:
                total_rows = int(row["total_rows"])
            if row.get("unknown_identity_groups") is not None:
                unknown_identity_groups = int(row["unknown_identity_groups"])
            queryid = row.get("queryid")
            if queryid is None or re.fullmatch(r"-?[0-9]+", str(queryid)) is None:
                continue
            if len(selected) >= 500:
                continue
            selected.append(
                {
                    "queryid": str(queryid),
                    "query_category": safe_query_category("other"),
                    "backend": "postgres",
                    "calls": int(row["calls"] or 0),
                    "total_exec_ms": round(float(row["total_exec_ms"] or 0), 6),
                    "mean_exec_ms": round(float(row["mean_exec_ms"] or 0), 6),
                    "rows": int(row["rows"] or 0),
                    "shared_blks_hit": int(row["shared_blks_hit"] or 0),
                    "shared_blks_read": int(row["shared_blks_read"] or 0),
                    "temp_blks_written": int(row["temp_blks_written"] or 0),
                }
            )
        truncated = total_rows > 500
        snapshot = {
            "available": stats_reset is not None and dealloc is not None,
            "rows": selected,
            "stats_reset": stats_reset,
            "dealloc": dealloc,
            "total_rows": total_rows,
            "truncated": truncated,
            "unknown_identity_groups": unknown_identity_groups,
            "complete": not truncated and unknown_identity_groups == 0,
        }
        if not snapshot["available"]:
            snapshot["error_class"] = "other"
            snapshot["reason"] = "reset_metadata_unavailable"
        return snapshot
    except Exception as exc:
        return {"available": False, "error_class": safe_error_class(type(exc).__name__), "rows": []}


async def ready_vote_explain_evidence(
    fixture_marker: str,
) -> dict[str, object]:
    """EXPLAIN the three hot statements against one retained fixture row.

    The SELECTs are read-only. The upsert is deliberately executed inside an
    explicit transaction and rolled back after deferred constraints are made
    immediate, so trigger timing is observed without leaving a vote or counter
    mutation behind.
    """

    class ExplainRollback(Exception):
        pass

    def summarize_plan(plan: object) -> dict[str, object]:
        """Keep EXPLAIN's numeric bottleneck signals without plan literals."""

        node_counts: Counter[str] = Counter()
        numeric: dict[str, list[float]] = defaultdict(list)
        allowed_nodes = {
            "aggregate",
            "append",
            "bitmap_heap_scan",
            "bitmap_index_scan",
            "delete",
            "hash_join",
            "index_scan",
            "insert",
            "limit",
            "modify_table",
            "nested_loop",
            "result",
            "seq_scan",
            "sort",
            "update",
            "window_aggregate",
            "other",
        }
        numeric_keys = {
            "Actual Rows": "actual_rows",
            "Actual Loops": "actual_loops",
            "Actual Total Time": "actual_total_time_ms",
            "Actual Startup Time": "actual_startup_time_ms",
            "Plan Rows": "plan_rows",
            "Plan Width": "plan_width",
            "Shared Hit Blocks": "shared_hit_blocks",
            "Shared Read Blocks": "shared_read_blocks",
            "Shared Dirtied Blocks": "shared_dirtied_blocks",
            "Shared Written Blocks": "shared_written_blocks",
            "Temp Read Blocks": "temp_read_blocks",
            "Temp Written Blocks": "temp_written_blocks",
            "WAL Records": "wal_records",
            "WAL FPI": "wal_fpi",
            "WAL Bytes": "wal_bytes",
            "Planning Time": "planning_time_ms",
            "Execution Time": "execution_time_ms",
        }

        def visit(value: object) -> None:
            if isinstance(value, list):
                for child in value:
                    visit(child)
                return
            if not isinstance(value, dict):
                return
            raw_node = str(value.get("Node Type") or "").strip().lower().replace(" ", "_")
            if raw_node:
                node_counts[raw_node if raw_node in allowed_nodes else "other"] += 1
            for source_key, output_key in numeric_keys.items():
                candidate = value.get(source_key)
                if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                    number = float(candidate)
                    if math.isfinite(number) and number >= 0:
                        numeric[output_key].append(number)
            visit(value.get("Plan"))
            visit(value.get("Plans"))

        visit(plan)
        output: dict[str, object] = {
            "node_type_counts": dict(sorted(node_counts.items())),
        }
        for key, values in sorted(numeric.items()):
            output[key] = round(max(values), 6)
        return output

    try:
        async with session_factory()() as db_session:
            fixture = (
                await db_session.execute(
                    text(
                        """
                        SELECT
                            t.slug,
                            r.id AS round_id,
                            p.user_id,
                            s.token_digest,
                            COALESCE(v.choice, '') AS existing_choice
                        FROM platform.preprod_test_runs AS run
                        JOIN platform.tournaments AS t
                          ON t.description LIKE ('%' || run.marker || '%')
                        JOIN platform.tournament_deadlock_ready_rounds AS r
                          ON r.tournament_id = t.id
                         AND r.status = 'active'
                        JOIN platform.tournament_participants AS p
                          ON p.tournament_id = t.id
                         AND p.status NOT IN ('withdrawn', 'disqualified')
                        JOIN platform.sessions AS s
                          ON s.user_id = p.user_id
                         AND s.invalidated_at IS NULL
                        LEFT JOIN platform.tournament_deadlock_ready_votes AS v
                          ON v.round_id = r.id
                         AND v.user_id = p.user_id
                        WHERE run.marker = :fixture_marker
                          AND run.status IN ('running', 'passed')
                        ORDER BY t.created_at DESC, r.id DESC
                        LIMIT 1
                        """
                    ),
                    {"fixture_marker": fixture_marker},
                )
            ).mappings().first()
            if fixture is None:
                return {
                    "available": False,
                    "error_class": "fixture_not_found",
                }

            explain_params = {
                "token_digest": str(fixture["token_digest"]),
                "now": datetime.now(UTC),
                "slug": str(fixture["slug"]),
                "user_id": str(fixture["user_id"]),
                "round_id": int(fixture["round_id"]),
                "vote_id": str(uuid4()),
                "choice": "no" if str(fixture["existing_choice"]) == "yes" else "yes",
                "responded_at": datetime.now(UTC),
            }

            async def explain(statement: str, parameters: dict[str, object]) -> object:
                result = await db_session.execute(
                    text("EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) " + statement),
                    parameters,
                )
                return result.scalar_one()

            auth_plan = await explain(
                """
                SELECT s.user_id
                FROM platform.sessions AS s
                JOIN platform.users AS u ON u.id = s.user_id
                WHERE s.token_digest = :token_digest
                  AND s.invalidated_at IS NULL
                  AND s.expires_at > :now
                  AND u.status = 'active'
                  AND (u.email IS NULL OR u.email_verified_at IS NOT NULL)
                LIMIT 1
                """,
                explain_params,
            )
            preflight_plan = await explain(
                """
                SELECT
                    t.id,
                    t.slug,
                    t.format_slug,
                    t.status,
                    t.registration_closes_at,
                    t.ready_check_starts_at,
                    t.ready_check_ends_at,
                    t.automation_ready_check_closed_at,
                    EXISTS (
                        SELECT 1 FROM platform.tournament_participants AS p
                        WHERE p.tournament_id = t.id
                          AND p.user_id = :user_id
                          AND p.status NOT IN ('withdrawn', 'disqualified')
                    ) AS has_participant,
                    EXISTS (
                        SELECT 1 FROM platform.deadlock_profiles AS dp
                        WHERE dp.user_id = :user_id
                    ) AS has_deadlock_profile,
                    EXISTS (
                        SELECT 1 FROM platform.tournament_deadlock_assignment_runs AS ar
                        WHERE ar.tournament_id = t.id
                          AND ar.status = 'locked'
                    ) AS has_locked_roster,
                    rr.id AS ready_round_id,
                    rr.tournament_id AS ready_round_tournament_id,
                    rr.status AS ready_round_status,
                    COALESCE(jsonb_array_length(rr.eligible_user_ids::jsonb), 0)
                        AS eligible_participant_count,
                    (
                        COALESCE(jsonb_array_length(rr.eligible_user_ids::jsonb), 0) = 0
                        OR rr.eligible_user_ids::jsonb ? :user_id
                    ) AS user_is_eligible
                FROM platform.tournaments AS t
                LEFT JOIN platform.tournament_deadlock_ready_rounds AS rr
                  ON rr.tournament_id = t.id
                 AND rr.status = 'active'
                WHERE t.slug = :slug
                LIMIT 1
                """,
                explain_params,
            )
            # End the read-only transaction before opening the write-capable
            # diagnostic transaction used for the rollback-safe upsert plan.
            await db_session.rollback()
            plans: dict[str, object] = {
                "auth": summarize_plan(auth_plan),
                "preflight": summarize_plan(preflight_plan),
            }
            async with db_session.begin():
                plans["upsert"] = summarize_plan(await explain(
                    """
                    INSERT INTO platform.tournament_deadlock_ready_votes
                        (id, round_id, user_id, choice, responded_at)
                    VALUES (:vote_id, :round_id, :user_id, :choice, :responded_at)
                    ON CONFLICT (round_id, user_id) DO UPDATE
                    SET choice = :choice,
                        responded_at = :responded_at,
                        updated_at = :responded_at
                    WHERE platform.tournament_deadlock_ready_votes.choice <> :choice
                    RETURNING id
                    """,
                    explain_params,
                ))
                await db_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
                raise ExplainRollback
    except ExplainRollback:
        return {"available": True, "plans": plans}
    except Exception as exc:
        return {"available": False, "error_class": safe_error_class(type(exc).__name__)}


def postgres_statement_delta(
    before: dict[str, object],
    after: dict[str, object],
) -> dict[str, object]:
    if not before.get("available") or not after.get("available"):
        return {"available": False, "complete": False, "reason": "snapshot_unavailable", "rows": []}
    before_reset = before.get("stats_reset")
    after_reset = after.get("stats_reset")
    if not isinstance(before_reset, str) or not isinstance(after_reset, str):
        return {
            "available": False,
            "complete": False,
            "reason": "reset_metadata_unavailable",
            "rows": [],
        }
    if before_reset != after_reset:
        return {"available": False, "complete": False, "reason": "statistics_reset", "rows": []}
    before_dealloc = safe_int(before.get("dealloc"))
    after_dealloc = safe_int(after.get("dealloc"))
    if before_dealloc is None or after_dealloc is None:
        return {
            "available": False,
            "complete": False,
            "reason": "deallocation_metadata_unavailable",
            "rows": [],
        }
    if after_dealloc < before_dealloc:
        return {"available": False, "complete": False, "reason": "counter_regression", "rows": []}
    if after_dealloc > before_dealloc:
        return {"available": False, "complete": False, "reason": "statement_eviction", "rows": []}

    def index_rows(
        snapshot: dict[str, object],
    ) -> tuple[dict[str, dict[str, object]], int, int]:
        candidates: dict[str, list[dict[str, object]]] = defaultdict(list)
        invalid = 0
        for row in snapshot.get("rows", []):
            if not isinstance(row, dict):
                invalid += 1
                continue
            queryid = row.get("queryid")
            normalized_queryid = _valid_queryid(queryid)
            if normalized_queryid is None:
                invalid += 1
                continue
            candidates[normalized_queryid].append(row)
        indexed = {key: values[0] for key, values in candidates.items() if len(values) == 1}
        ambiguous = sum(len(values) for values in candidates.values() if len(values) > 1)
        return indexed, ambiguous, invalid

    before_rows, before_ambiguous, before_invalid = index_rows(before)
    after_rows, after_ambiguous, after_invalid = index_rows(after)
    before_unknown = max(0, safe_int(before.get("unknown_identity_groups")) or 0) + before_invalid
    after_unknown = max(0, safe_int(after.get("unknown_identity_groups")) or 0) + after_invalid
    before_complete = (
        before.get("complete") is True
        and before.get("truncated") is False
        and before_unknown == 0
        and before_ambiguous == 0
    )
    before_total = safe_int(before.get("total_rows"))
    before_complete = before_complete and before_total is not None and before_total == (
        len(before_rows) + before_unknown
    )

    delta_rows = []
    after_only_rows = 0
    excluded_after_only_rows = 0
    matched_rows = 0
    counter_fields = (
        "calls",
        "total_exec_ms",
        "rows",
        "shared_blks_hit",
        "shared_blks_read",
        "temp_blks_written",
    )
    for key, row in after_rows.items():
        previous = before_rows.get(key)
        if previous is None:
            after_only_rows += 1
            if not before_complete:
                excluded_after_only_rows += 1
                continue
            previous = {}
        else:
            matched_rows += 1
        deltas: dict[str, int | float] = {}
        for field in counter_fields:
            current = row.get(field, 0)
            prior = previous.get(field, 0)
            try:
                current_number = float(current) if field == "total_exec_ms" else int(current)
                prior_number = float(prior) if field == "total_exec_ms" else int(prior)
            except (TypeError, ValueError, OverflowError):
                return {
                    "available": False,
                    "complete": False,
                    "reason": "counter_unavailable",
                    "rows": [],
                }
            if current_number < prior_number:
                return {
                    "available": False,
                    "complete": False,
                    "reason": "counter_regression",
                    "rows": [],
                }
            deltas[field] = current_number - prior_number
        calls = int(deltas["calls"])
        total_ms = float(deltas["total_exec_ms"])
        if calls == 0 and total_ms == 0:
            continue
        delta = {
            "queryid": key,
            "query_category": safe_query_category(row.get("query_category")),
            "backend": "postgres",
            "calls": calls,
            "total_exec_ms": round(total_ms, 6),
            "mean_exec_ms": round(total_ms / calls, 6) if calls else 0.0,
        }
        for field in counter_fields[2:]:
            delta[field] = int(deltas[field])
        delta_rows.append(delta)
    delta_rows.sort(key=lambda row: float(row["total_exec_ms"]), reverse=True)
    after_truncated = after.get("truncated") is True
    after_ambiguous = after_ambiguous > 0
    after_total = safe_int(after.get("total_rows"))
    after_complete = (
        after.get("complete") is True
        and not after_truncated
        and after_unknown == 0
        and not after_ambiguous
        and after_total is not None
        and after_total == len(after_rows) + after_unknown
    )
    complete = (
        before_complete
        and after_complete
        and excluded_after_only_rows == 0
    )
    return {
        "available": True,
        "complete": complete,
        "reason": "complete" if complete else "partial_coverage",
        "rows": delta_rows,
        "matched_rows": matched_rows,
        "after_only_rows": after_only_rows,
        "excluded_after_only_rows": excluded_after_only_rows,
        "unknown_identity_groups": before_unknown + after_unknown,
        "before_unknown_identity_groups": before_unknown,
        "after_unknown_identity_groups": after_unknown,
        "before_truncated": before.get("truncated") is True,
        "after_truncated": after_truncated,
        "ambiguous_rows": before_ambiguous + after_ambiguous,
    }


def _valid_queryid(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    raw = str(value)
    if re.fullmatch(r"-?[0-9]{1,19}", raw) is None:
        return None
    try:
        number = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return str(number) if -(2**63) <= number <= (2**63 - 1) else None


_SAFE_PROCESS_LABELS = frozenset(
    {
        "deadlock-api",
        "deadlock-web",
        "deadlock-worker",
        "postgresql",
        "redis-server",
        "nginx",
        "load-generator",
    }
)


def _safe_postgres_wait_snapshot(value: object) -> dict[str, object]:
    """Keep timeline wait evidence to bounded labels and numeric aggregates."""

    if not isinstance(value, dict):
        return {}
    output: dict[str, object] = {}
    for key in (
        "lock_waiters",
        "waiting_backends",
        "active_backends",
        "ungranted_locks",
        "backend_connections",
    ):
        number = safe_int(value.get(key))
        if number is not None:
            output[key] = number
    for key in ("max_waiting_query_ms", "max_lock_waiting_query_ms"):
        raw = value.get(key)
        number = finite_number(raw)
        if number is not None:
            output[key] = number
    wait_counts: Counter[str] = Counter()
    raw_wait_counts = value.get("wait_state_counts")
    if isinstance(raw_wait_counts, dict):
        for raw_state, raw_count in raw_wait_counts.items():
            count = safe_int(raw_count)
            if count is not None:
                wait_counts[safe_wait_state(raw_state)] += count
    output["wait_state_counts"] = dict(sorted(wait_counts.items()))
    ownership: Counter[str] = Counter()
    raw_ownership = value.get("backend_ownership")
    if isinstance(raw_ownership, list):
        for entry in raw_ownership:
            if not isinstance(entry, dict):
                continue
            count = safe_int(entry.get("current"))
            if count is not None:
                ownership[safe_backend(entry.get("application_name"))] += count
    output["backend_ownership"] = dict(sorted(ownership.items()))
    if "error_class" in value:
        output["error_class"] = safe_error_class(value.get("error_class"))
    return output


def _safe_process_lifecycle(value: object) -> dict[str, dict[str, int]]:
    """Drop PID/start-time identities while retaining restart counts."""

    if not isinstance(value, dict):
        return {}
    output: dict[str, dict[str, int]] = {}
    for raw_label, raw_row in value.items():
        label = str(raw_label)
        if label not in _SAFE_PROCESS_LABELS or not isinstance(raw_row, dict):
            continue
        new_processes = raw_row.get("new_processes")
        missing_processes = raw_row.get("missing_processes")
        output[label] = {
            "new_process_count": len(new_processes) if isinstance(new_processes, list) else 0,
            "missing_process_count": len(missing_processes) if isinstance(missing_processes, list) else 0,
        }
    return output


def _public_timeline_sample_row(sample: dict[str, object]) -> dict[str, object]:
    """Project one producer sample into the closed public timeline shape."""

    tcp_connections = sample.get("postgres_tcp_connections")
    postgres_tcp_established: object = None
    if isinstance(tcp_connections, dict):
        postgres_tcp_established = tcp_connections.get("established")
    waits = sample.get("postgres_waits")
    safe_waits = _safe_postgres_wait_snapshot(waits)
    processes = sample.get("processes")
    if not isinstance(processes, dict):
        processes = {}
    nginx_process = processes.get("nginx")
    nginx_cpu_status = "unknown"
    nginx_process_count = (
        safe_int(nginx_process.get("process_count"))
        if isinstance(nginx_process, dict)
        else None
    )
    nginx_cpu_percent = (
        finite_number(nginx_process.get("cpu_percent"))
        if isinstance(nginx_process, dict)
        else None
    )
    core_metrics = sample.get("cpu_per_core_percent")
    if (
        nginx_process_count is not None
        and nginx_process_count > 0
        and nginx_cpu_percent is not None
        and nginx_cpu_percent >= 0
        and isinstance(core_metrics, dict)
        and core_metrics
    ):
        nginx_cpu_status = "known"
    else:
        nginx_process = None
    return {
        "timestamp": sample.get("timestamp"),
        "cpu_per_core_percent": sample.get("cpu_per_core_percent"),
        "cpu_steal_per_core_percent": sample.get("cpu_steal_per_core_percent"),
        "postgres_cpu_percent": sample.get("postgres_cpu_percent"),
        "api_connections": sample.get("api_connections"),
        "postgres_tcp_established_connections": postgres_tcp_established,
        "postgres_backend_connections": safe_waits.get("backend_connections"),
        "postgres_backend_ownership": safe_waits.get("backend_ownership", {}),
        "tcp_socket_states": sample.get("tcp_socket_states"),
        "tcp_listen_counters": sample.get("tcp_listen_counters"),
        "conntrack": sample.get("conntrack"),
        "process_lifecycle": _safe_process_lifecycle(
            sample.get("process_lifecycle")
        ),
        "redis_connections": sample.get("redis_connections"),
        "gunicorn": sample.get("gunicorn"),
        "postgres_waits": safe_waits,
        "celery_backlog": sample.get("celery_backlog"),
        "api_process": processes.get("deadlock-api"),
        "web_process": processes.get("deadlock-web"),
        "nginx_cpu_status": nginx_cpu_status,
        "nginx_process": nginx_process,
    }


async def async_main() -> int:
    args = parse_args()
    progress_command_status = _record_progress_from_args(args)
    if progress_command_status is not None:
        return progress_command_status
    if os.geteuid() != 0:
        raise RuntimeError("external load observer must run as root")
    if not 0.25 <= args.interval <= 60:
        raise ValueError("observer interval must be between 0.25 and 60 seconds")
    if not 1 <= args.max_runtime <= 18_000:
        raise ValueError("observer max-runtime is outside the supported bound")
    if FIXTURE_MARKER_RE.fullmatch(args.fixture_marker) is None:
        raise ValueError("observer fixture-marker is invalid")
    if EXTERNAL_RUN_ID_RE.fullmatch(args.external_run_id) is None:
        raise ValueError("observer external-run-id is invalid")
    progress: ObserverProgressReceipt | None = None
    if any((args.run_attempt, args.source_sha, args.progress_path)):
        if args.run_attempt is None or args.source_sha is None or args.progress_path is None:
            raise ValueError("observer progress binding is incomplete")
        progress = ObserverProgressReceipt(
            args.progress_path,
            source_sha=args.source_sha,
            run_id=args.external_run_id,
            run_attempt=args.run_attempt,
            profile_id=args.profile_id,
        )
        progress.emit("observer_env_load", stop_marker_seen=False)
    load_env_file(args.env_file)
    os.environ["PLATFORM_RUNTIME_SERVICE"] = "observer"
    profile_dir_raw = os.environ.get("PLATFORM_READY_VOTE_CPU_PROFILE_DIR", "").strip()
    profile_dir = Path(profile_dir_raw) if profile_dir_raw else None
    if progress is not None:
        progress.emit("observer_db_before", stop_marker_seen=False)
    postgres_before = await postgres_statement_snapshot()

    sampler = SystemSampler(interval_seconds=args.interval)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signal_name, stop_event.set)
        except NotImplementedError:
            pass

    started_at = datetime.now(UTC)
    journal_since = started_at.strftime("%Y-%m-%d %H:%M:%S UTC")
    started_monotonic = time.monotonic()
    if progress is not None:
        progress.emit("sampler_start", stop_marker_seen=False)
    await sampler.start()
    profile_baseline = profile_artifact_snapshot(profile_dir) if profile_dir else None
    armed_worker_identities = api_worker_identities() if profile_dir else {}
    candidate_worker_count = len(armed_worker_identities)
    profiled_workers: list[int] = []
    arm_reasons: Counter[str] = Counter()
    arm_availability_reason: str | None = None
    flush_reasons: Counter[str] = Counter()
    flush_availability_reason: str | None = None
    if profile_dir:
        profiled_workers, arm_reasons, arm_availability_reason = _signal_api_workers_detailed(
            signal.SIGUSR1,
            armed_identities=armed_worker_identities,
        )
    armed_worker_identities = {
        pid: armed_worker_identities[pid]
        for pid in profiled_workers
        if pid in armed_worker_identities
    }
    timed_out = False
    last_progress_at = time.monotonic()
    try:
        while not args.stop_file.exists() and not stop_event.is_set():
            if time.monotonic() - started_monotonic >= args.max_runtime:
                timed_out = True
                break
            await asyncio.sleep(min(1.0, args.interval))
            now = time.monotonic()
            if progress is not None and now - last_progress_at >= 10:
                progress.emit("sampling", stop_marker_seen=False)
                last_progress_at = now
    finally:
        stop_marker_seen = args.stop_file.exists()
        if progress is not None and stop_marker_seen:
            progress.emit("stop_marker_seen", stop_marker_seen=True)
        if progress is not None:
            progress.emit("sampler_stop", stop_marker_seen=stop_marker_seen)
        await sampler.stop()
        flushed_workers: list[int] = []
        if profile_dir:
            flushed_workers, flush_reasons, flush_availability_reason = _signal_api_workers_detailed(
                signal.SIGUSR2,
                armed_identities=armed_worker_identities,
            )
    # Nginx buffers access records for up to five seconds. Let the final
    # records reach disk before taking the window's read-only snapshot.
    if progress is not None:
        progress.emit("post_stop_grace", stop_marker_seen=stop_marker_seen)
    await asyncio.sleep(6)
    if progress is not None:
        progress.emit("observer_db_after", stop_marker_seen=stop_marker_seen)
    postgres_after = await postgres_statement_snapshot()
    if progress is not None:
        progress.emit("observer_explain", stop_marker_seen=stop_marker_seen)
    postgres_explain = await ready_vote_explain_evidence(args.fixture_marker)

    finished_at = datetime.now(UTC)
    journal_until = finished_at.strftime("%Y-%m-%d %H:%M:%S UTC")
    if progress is not None:
        progress.emit("observer_journal_collect", stop_marker_seen=stop_marker_seen)
    request_perf_lines = collect_api_journal_lines(
        journal_since,
        journal_until,
        with_timestamps=True,
    )
    web_journal_lines = collect_web_journal_lines(
        journal_since,
        journal_until,
        with_timestamps=True,
    )
    if progress is not None:
        progress.emit("observer_nginx_collect", stop_marker_seen=stop_marker_seen)
    nginx_access_records = collect_nginx_access_records(started_at, finished_at)
    timeout_diagnostic_ids = load_timeout_diagnostic_ids(args.diagnostic_id_file)

    system_summary = sampler.summary()
    system_summary["timeline"] = [
        _public_timeline_sample_row(sample) for sample in sampler.samples
    ]

    if progress is not None:
        progress.emit("observer_summary_write", stop_marker_seen=stop_marker_seen)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1,
        "binding": {
            "fixture_marker": args.fixture_marker,
            "external_run_id": args.external_run_id,
            "complete": True,
        },
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "stop_file_seen": args.stop_file.exists(),
        "timed_out": timed_out,
        "system": system_summary,
        "measurement_scope": {
            "http_client": "external_load_runner_report",
            "server_request_perf_logs": "diagnostic_sample",
            "server_ssr_observability": "diagnostic_sample_plus_nginx_html_and_api_window",
            "note": (
                "The observer contains sampled API/SSR journal timings plus the "
                "bounded Nginx HTML/API timing window; full-population HTTP latency "
                "is in the external load runner report. API paths are emitted only "
                "as safe route classes."
            ),
            "timeout_diagnostics": bool(args.diagnostic_id_file),
        },
        "server_request_perf_logs": summarize_request_perf_logs(
            request_perf_lines,
            tournament_slug=None,
        ),
        "server_ssr_observability": summarize_ssr_observability(
            web_journal_lines,
            nginx_access_records,
            request_perf_lines,
            timeout_diagnostic_ids=timeout_diagnostic_ids,
        ),
        "cpu_profile": {
            **cpu_profile_summary(
                profile_dir,
                armed_identities=armed_worker_identities,
                baseline_artifacts=profile_baseline,
            ),
            "signal_delivery": {
                "arm": _signal_delivery_summary(
                    profiled_workers,
                    arm_reasons,
                    requested=candidate_worker_count,
                    availability_reason=arm_availability_reason,
                ),
                "flush": _signal_delivery_summary(
                    flushed_workers,
                    flush_reasons,
                    requested=len(armed_worker_identities),
                    availability_reason=flush_availability_reason,
                ),
            },
            "armed_workers": profiled_workers,
            "flushed_workers": flushed_workers,
            "armed_worker_identities": [
                {
                    key: identity[key]
                    for key in (
                        "pid",
                        "uid",
                        "ppid",
                        "start_time_ticks",
                        "master_pid",
                        "master_uid",
                        "master_start_time_ticks",
                    )
                    if key in identity
                }
                for _pid, identity in sorted(armed_worker_identities.items())
            ],
        },
        "postgres_stat_statements": {
            "before": postgres_before,
            "after": postgres_after,
            "delta": postgres_statement_delta(postgres_before, postgres_after),
        },
        "postgres_explain": postgres_explain,
    }
    args.output.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return 0 if not timed_out else 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(async_main()))
