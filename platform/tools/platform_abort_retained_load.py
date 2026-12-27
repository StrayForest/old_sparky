#!/usr/bin/env python3
"""Stop only one exact production retained-load supervisor process tree."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

# This CLI is executed with ``python -I`` by the production cleanup wrapper.
# Isolated mode intentionally excludes the working directory and ambient
# PYTHONPATH, so resolve only the immutable script's trusted sibling roots.
ACTIVE_PLATFORM_ROOT = Path("/opt/oldsparky/platform/current")
ACTIVE_TOOLS_ROOT = ACTIVE_PLATFORM_ROOT / "tools"
SCRIPT_FILE = Path(__file__).resolve()
IS_ROOT_STAGED_HELPER = (
    SCRIPT_FILE.parent.parent == Path("/run")
    and SCRIPT_FILE.parent.name.startswith("oldsparky-retained-abort-")
)
if IS_ROOT_STAGED_HELPER:
    # The recovery workflow stages this exact digest-verified helper under a
    # root-only /run directory. Its support modules stay bound to the active
    # release, whose SHA is checked against the selected run before mutation.
    sys.path.insert(0, str(ACTIVE_PLATFORM_ROOT))
    sys.path.insert(0, str(ACTIVE_TOOLS_ROOT))
else:
    PLATFORM_ROOT = SCRIPT_FILE.parents[1]
    TOOLS_ROOT = SCRIPT_FILE.parent
    sys.path.insert(0, str(PLATFORM_ROOT))
    sys.path.insert(0, str(TOOLS_ROOT))

try:
    from tools.platform_evidence_sanitizer import project_public_artifact, sanitize_log_file
    from tools.platform_retained_load_export_executor import (
        ExportCleanupError,
        LOAD_PREFIX,
        TMP_ROOT,
        resolve_artifact_identity,
    )
except ModuleNotFoundError:  # Direct execution from platform/tools.
    from platform_evidence_sanitizer import project_public_artifact, sanitize_log_file
    from platform_retained_load_export_executor import (
        ExportCleanupError,
        LOAD_PREFIX,
        TMP_ROOT,
        resolve_artifact_identity,
    )

SCRIPT_PATHS = {
    "/opt/oldsparky/platform/current/tools/platform_production_external_fixture_qa.sh",
}
OBSERVER_PATH = "/opt/oldsparky/platform/current/tools/platform_external_load_observer.py"
LOCK_PATH = "/run/lock/oldsparky-retained-load-matrix.lock"
RELEASE_LOCK_PATH = "/run/lock/oldsparky-platform-release.lock"
CONFIRMATION = "ABORT-PRODUCTION-RETAINED-LOAD"
RELEASE_PATH = "/opt/oldsparky/platform/current/RELEASE.json"
RUN_ROOT_BASE = Path("/opt/oldsparky/platform/shared/production-retained-matrix")
ABORT_EXPORT_BASE = Path("/tmp")
SUPERVISOR_EXPORT_BASE = TMP_ROOT
RUN_ID_RE = re.compile(r"^[1-9][0-9]{0,31}$")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-no-active-run", metavar="LOAD_RUN_ID")
    parser.add_argument("--recovery-workflow-sha")
    parser.add_argument("--recovery-helper-sha256")
    parser.add_argument("--expected-runner-sha")
    parser.add_argument("--terminal-run-status")
    parser.add_argument("--terminal-run-conclusion")
    parser.add_argument("--terminal-run-workflow-id")
    parser.add_argument("--terminal-run-head-sha")
    parser.add_argument("--terminal-run-job-count")
    parser.add_argument("--terminal-run-failure-job-count")
    parser.add_argument("--terminal-run-projection-sha256")
    parser.add_argument("confirmation", nargs="?")
    parser.add_argument("target_sha", nargs="?")
    parser.add_argument("load_run_id", nargs="?")
    parser.add_argument("load_run_attempt", nargs="?")
    return parser.parse_args()


def cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (FileNotFoundError, PermissionError, OSError):
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def all_process_ids() -> list[int]:
    result: list[int] = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            result.append(int(entry.name))
    return result


def exact_roots(run_id: str) -> set[int]:
    """Find exact run-owned roots, including a reparented observer or setup child."""
    roots: set[int] = set()
    for pid in all_process_ids():
        args = [os.fsencode(argument) for argument in cmdline(pid)]
        if _is_run_owned_process(args, run_id):
            roots.add(pid)
    return roots


def _is_run_owned_process(args: list[bytes], run_id: str) -> bool:
    """Match only fixed fixture/observer commands or the exact run export path."""

    encoded_run_id = run_id.encode("ascii")
    if any(os.fsencode(path) in args for path in SCRIPT_PATHS) and encoded_run_id in args:
        return True
    observer_path = os.fsencode(OBSERVER_PATH)
    if observer_path in args:
        for index, argument in enumerate(args[:-1]):
            if argument == b"--external-run-id" and args[index + 1] == encoded_run_id:
                return True
    run_root = os.fsencode(str(RUN_ROOT_BASE / f"gha-{run_id}"))
    return any(argument == run_root or argument.startswith(run_root + b"/") for argument in args)


def children_by_parent() -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for pid in all_process_ids():
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        except (FileNotFoundError, PermissionError, OSError):
            continue
        close = raw.rfind(")")
        if close < 0:
            continue
        fields = raw[close + 2 :].split()
        if len(fields) < 2:
            continue
        try:
            parent = int(fields[1])
        except ValueError:
            continue
        children.setdefault(parent, []).append(pid)
    return children


def process_tree(roots: set[int]) -> set[int]:
    children = children_by_parent()
    result = set(roots)
    pending = list(roots)
    while pending:
        parent = pending.pop()
        for child in children.get(parent, []):
            if child not in result:
                result.add(child)
                pending.append(child)
    return result


def alive(pids: set[int]) -> set[int]:
    return {pid for pid in pids if Path(f"/proc/{pid}").exists()}


def _process_start_time(pid: int) -> int | None:
    """Read Linux /proc stat start ticks to reject PID reuse before signaling."""

    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError("cannot revalidate exact retained-load process identity") from exc
    return _start_ticks_from_stat(raw)


def _start_ticks_from_stat(raw: bytes) -> int:
    close = raw.rfind(b")")
    fields = raw[close + 2 :].split() if close >= 0 else []
    # The suffix begins at field 3 (state); starttime is field 22.
    if len(fields) <= 19 or not fields[1].isdigit() or not fields[19].isdigit():
        raise RuntimeError("exact retained-load process identity is malformed")
    return int(fields[19])


def signal_tree(
    pids: set[int], identities: dict[int, int], signum: signal.Signals
) -> None:
    for pid in sorted(pids, reverse=True):
        if pid == os.getpid():
            continue
        expected_start = identities.get(pid)
        if expected_start is None:
            raise RuntimeError("exact retained-load process identity is unavailable")
        actual_start = _process_start_time(pid)
        if actual_start is None:
            continue
        if actual_start != expected_start:
            raise RuntimeError("retained-load process identity changed before signal")
        try:
            os.kill(pid, signum)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            raise RuntimeError("cannot signal exact retained-load process") from exc


def process_snapshot(pids: set[int]) -> str:
    if not pids:
        return '{"schema":1,"process_count":0,"snapshot_available":false}\n'
    result = subprocess.run(
        [
            "ps",
            "-o",
            "pid=",
            "-p",
            ",".join(str(pid) for pid in sorted(pids)),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    # The abort artifact needs only bounded process-count evidence; retain no
    # command line, release path, URL or argument from the exact process tree.
    process_count = sum(1 for line in (result.stdout or "").splitlines() if line.strip())
    return json.dumps(
        {
            "schema": 1,
            "process_count": process_count,
            "snapshot_available": bool(result.stdout),
        },
        sort_keys=True,
    ) + "\n"


def _safe_process_snapshot(snapshot: str) -> dict[str, object]:
    """Project an abort snapshot even when called with a non-production value."""

    try:
        payload = json.loads(snapshot)
    except (TypeError, UnicodeError, json.JSONDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    process_count = payload.get("process_count")
    if (
        isinstance(process_count, bool)
        or not isinstance(process_count, int)
        or process_count < 0
        or process_count > 100_000
    ):
        process_count = 0
    snapshot_available = payload.get("snapshot_available")
    if type(snapshot_available) is not bool:
        snapshot_available = False
    return {
        "schema": 1,
        "process_count": process_count,
        "snapshot_available": snapshot_available,
    }


def _safe_matrix_summary(source: Path, destination: Path) -> None:
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    rows = payload.get("rows") if isinstance(payload.get("rows"), list) else []
    safe_rows = []
    for row in rows[:20]:
        if not isinstance(row, dict):
            continue
        result = row.get("result") if isinstance(row.get("result"), dict) else {}
        synthetic_users = row.get("synthetic_users")
        if (
            isinstance(synthetic_users, bool)
            or not isinstance(synthetic_users, int)
            or synthetic_users < 0
            or synthetic_users > 1_000_000_000
        ):
            synthetic_users = 0
        safe_rows.append(
            {
                "synthetic_users": synthetic_users,
                "result": {
                    "passed": result.get("passed") is True,
                },
            }
        )
    def safe_count(key: str) -> int:
        value = payload.get(key)
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 0 <= value <= 1_000_000_000
        ):
            return value
        return 0

    mode = payload.get("mode")
    if not isinstance(mode, str) or mode not in {"scale", "read-mix", "write-burst"}:
        mode = "other"
    destination.write_text(
        json.dumps(
            {
                "schema": 1,
                "mode": mode,
                "passed": payload.get("passed") is True,
                "control_account_preserved": payload.get("control_account_preserved") is True,
                "completed_tournaments": safe_count("completed_tournaments"),
                "completed_users": safe_count("completed_users"),
                "rows": safe_rows,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _project_server_observability(source: Path, destination: Path) -> None:
    """Export only aggregate observer evidence; keep identities private."""

    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        payload = {}
    projected = project_public_artifact("server_observability", payload)
    destination.write_text(
        json.dumps(projected, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _closed_root_json(path: Path, *, maximum: int) -> dict[str, object] | None:
    """Read one private root-owned canonical JSON record without following links."""

    try:
        before = path.lstat()
        if (
            not path.is_absolute()
            or not stat.S_ISREG(before.st_mode)
            or before.st_uid != 0
            or before.st_gid != 0
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_size > maximum
        ):
            return None
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
                or opened.st_uid != 0
                or opened.st_gid != 0
                or opened.st_nlink != 1
                or stat.S_IMODE(opened.st_mode) != 0o600
                or opened.st_size != before.st_size
            ):
                return None
            raw = os.read(descriptor, maximum + 1)
            if os.fstat(descriptor).st_ctime_ns != opened.st_ctime_ns or not os.path.samestat(opened, path.lstat()):
                return None
        finally:
            os.close(descriptor)
        if len(raw) != before.st_size or len(raw) > maximum or not raw.endswith(b"\n"):
            return None

        payload = json.loads(raw.decode("ascii"), object_pairs_hook=_reject_duplicate_keys)
        if not isinstance(payload, dict):
            return None
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
        if canonical != raw:
            return None
        return payload
    except (OSError, ValueError, TypeError, RecursionError):
        return None


LIFECYCLE_KIND = "tournament_lifecycle_10k_v1"
LIFECYCLE_PROFILE = "tournament-lifecycle-10k-v1"
PRIVATE_READY_KIND = "external_load"
TERMINAL_FIXTURE_KINDS = frozenset({LIFECYCLE_KIND, PRIVATE_READY_KIND})
ABORT_FIXTURE_KINDS = frozenset({
    *TERMINAL_FIXTURE_KINDS,
    "cpu_diagnostic_only_v1",
    "ssr_capacity_diagnostic_v1",
    "ssr_html_capacity_diagnostic_v1",
    "ssr_html_capacity_composite_diagnostic_v1",
})


def _private_ready_report_digest(
    run_root: Path,
    runner_sha: str,
    app_sha: str,
    *,
    manifest: dict[str, object] | None = None,
    dimensions: tuple[int, int] | None = None,
) -> str | None:
    """Bind the completed private inventory, including after credential removal."""
    path = run_root / "external-vote" / "external-vote.json"
    report = _closed_root_json(path, maximum=1_048_576)
    if not report or report.get("report_path") != str(path):
        return None
    meta = report.get("external_vote")
    if not isinstance(meta, dict) or set(meta) != {
        "fixture_kind", "tournament_count", "users_per_tournament", "manifest_user_count",
        "preparation_origin", "measurement_origin",
    }:
        return None
    count, width = meta["tournament_count"], meta["users_per_tournament"]
    binding_digest = report.get("source_binding_sha256")
    binding_valid = (
        binding_digest is None if runner_sha == app_sha
        else isinstance(binding_digest, str) and re.fullmatch(r"[a-f0-9]{64}", binding_digest)
    )
    marker = report.get("marker")
    if (
        report.get("passed") is not True or report.get("mode") != "write-burst"
        or report.get("origin_class") != "production_origin"
        or report.get("tournament_visibility") != "invite_only"
        or report.get("invite_code_present") is not True
        or report.get("runner_sha") != runner_sha or report.get("app_target_sha") != app_sha
        or "source_binding_sha256" not in report or not binding_valid
        or not isinstance(marker, str) or not re.fullmatch(r"preprod[0-9]{12}[0-9a-f]{4}", marker)
        or meta["fixture_kind"] != "external_ready_private_v1"
        or meta["measurement_origin"] != "https://old-sparky.com"
        or meta["preparation_origin"] != "http://127.0.0.1:8010"
        or type(count) is not int or not 1 <= count <= 40
        or type(width) is not int or not 14 <= width <= 500
        or (dimensions is not None and dimensions != (count, width))
        or any(type(n) is not int or n != count * width for n in (
            report.get("requested_users"), report.get("created_users"), meta["manifest_user_count"]
        ))
    ):
        return None
    for field, size in (("tournament_ids", count), ("user_ids", count * width)):
        ids = report.get(field)
        if (not isinstance(ids, list) or len(ids) != size
                or not all(isinstance(uid, str) and re.fullmatch(
                    r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", uid
                ) for uid in ids) or len(set(ids)) != size):
            return None
    if manifest is not None:
        if (
            not isinstance(manifest, dict) or set(manifest) != {
                "schema", "purpose", "origin", "session_cookie_name", "csrf_cookie_name",
                "marker", "created_at", "tournaments", "users", "runner_sha", "app_target_sha",
                "source_binding", "source_binding_sha256",
            }
            or type(manifest["schema"]) is not int or manifest["schema"] != 2
            or manifest["purpose"] != "external_ready_vote" or manifest["origin"] != meta["measurement_origin"]
            or manifest["runner_sha"] != runner_sha or manifest["app_target_sha"] != app_sha
            or manifest["marker"] != marker or manifest["source_binding_sha256"] != binding_digest
            or not isinstance(manifest["created_at"], str)
            or any(not isinstance(manifest[k], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", manifest[k])
                   for k in ("session_cookie_name", "csrf_cookie_name"))
            or not isinstance(manifest["users"], list) or len(manifest["users"]) != count * width
            or not isinstance(manifest["tournaments"], list) or len(manifest["tournaments"]) != count
        ):
            return None
        binding = manifest["source_binding"]
        if runner_sha == app_sha:
            if binding is not None:
                return None
        else:
            from tools.platform_noop_source_binding import read_active_release_identity, validate_active_runtime_tuple

            try:
                checked = validate_active_runtime_tuple(
                    binding, read_active_release_identity(), expected_runner_sha=runner_sha,
                )
                canonical = json.dumps(checked, sort_keys=True, allow_nan=False, separators=(",", ":"))
            except (OSError, RuntimeError, TypeError, ValueError):
                return None
            if checked["app_target_sha"] != app_sha or hashlib.sha256(canonical.encode("ascii")).hexdigest() != binding_digest:
                return None
        for index, row in enumerate(manifest["tournaments"]):
            slug = f"wb{index + 1:02d}-{marker[-10:]}-exter"
            if (row != {"id": report["tournament_ids"][index], "slug": slug, "user_count": width}
                    or type(row["user_count"]) is not int):
                return None
            for offset in range(index * width, (index + 1) * width):
                user = manifest["users"][offset]
                if (not isinstance(user, dict)
                        or set(user) != {"user_id", "tournament_slug", "session_token", "csrf_token"}
                        or user["user_id"] != report["user_ids"][offset] or user["tournament_slug"] != slug
                        or any(not isinstance(user[k], str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,1024}", user[k])
                               for k in ("session_token", "csrf_token"))):
                    return None
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
    return hashlib.sha256(canonical).hexdigest()


def _diagnostic_abort_binding(
    run_id: str,
    run_attempt: str,
    target_sha: str,
    expected_runner_sha: str | None = None,
) -> dict[str, object] | None:
    """Validate a fixture's run, runner-source and active-app binding."""

    expected_runner_sha = target_sha if expected_runner_sha is None else expected_runner_sha

    run_root = RUN_ROOT_BASE / f"gha-{run_id}"
    root_meta = None
    try:
        root_meta = run_root.lstat()
    except OSError:
        return None
    if (
        not stat.S_ISDIR(root_meta.st_mode)
        or root_meta.st_uid != 0
        or root_meta.st_gid != 0
        or root_meta.st_nlink < 2
        or stat.S_IMODE(root_meta.st_mode) != 0o700
    ):
        return None
    marker = _closed_root_json(run_root / "diagnostic-abort-binding.json", maximum=4096)
    private_ready = isinstance(marker, dict) and marker.get("fixture_kind") == PRIVATE_READY_KIND
    if not isinstance(marker, dict) or set(marker) != {
        "schema", "fixture_kind", "external_run_id", "external_run_attempt",
        "source_sha", "app_target_sha", "input_handoff_sha256",
        "fixture_manifest_sha256",
        *({"fixture_report_sha256"} if private_ready else set()),
    }:
        return None
    if (
        type(marker.get("schema")) is not int
        or marker.get("schema") != 1
        or not isinstance(marker.get("fixture_kind"), str)
        or marker.get("fixture_kind") not in ABORT_FIXTURE_KINDS
        or marker.get("external_run_id") != run_id
        or marker.get("external_run_attempt") != run_attempt
        or marker.get("source_sha") != expected_runner_sha
        or marker.get("app_target_sha") != target_sha
        or not isinstance(marker.get("input_handoff_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", str(marker.get("input_handoff_sha256"))) is None
        or not isinstance(marker.get("fixture_manifest_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", str(marker.get("fixture_manifest_sha256"))) is None
    ):
        return None
    external_vote_root = run_root / "external-vote"
    try:
        vote_root_meta = external_vote_root.lstat()
        if (
            not stat.S_ISDIR(vote_root_meta.st_mode)
            or vote_root_meta.st_uid != 0
            or vote_root_meta.st_gid != 0
            or vote_root_meta.st_nlink < 2
            or stat.S_IMODE(vote_root_meta.st_mode) != 0o700
        ):
            return None
    except OSError:
        return None

    manifest_path = external_vote_root / "manifest.json"
    lifecycle = marker["fixture_kind"] == LIFECYCLE_KIND
    limit = 24 * 1024 * 1024 if lifecycle or private_ready else 1_048_576
    if private_ready and (
        not isinstance(marker["fixture_report_sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", marker["fixture_report_sha256"])
    ):
        return None
    attempt = None
    if lifecycle:
        attempt = _closed_root_json(run_root / "lifecycle-attempt.json", maximum=4096)
        if (not attempt or attempt.get("fixture_kind") != LIFECYCLE_KIND
                or attempt.get("external_run_id") != run_id or attempt.get("external_run_attempt") != run_attempt
                or attempt.get("source_git_sha") != expected_runner_sha or attempt.get("app_target_sha") != target_sha
                or attempt.get("input_handoff_sha256") != marker["input_handoff_sha256"]
                or re.fullmatch(r"preprod[0-9]{12}[0-9a-f]{4}", str(attempt.get("marker"))) is None):
            return None
    try:
        manifest_meta = manifest_path.lstat()
    except FileNotFoundError:
        # The fixture supervisor writes this root-owned marker only after it
        # has validated and hashed the exact credential-bearing manifest. It
        # then deliberately removes that manifest after observer capture.
        # The persisted marker is the durable abort binding; the raw session
        # credential is not required to stop the exact run-owned process tree.
        if private_ready and _private_ready_report_digest(
            run_root, expected_runner_sha, target_sha
        ) != marker["fixture_report_sha256"]:
            return None
        return marker
    except OSError:
        return None
    try:
        if (
            not stat.S_ISREG(manifest_meta.st_mode)
            or manifest_meta.st_uid != 0
            or manifest_meta.st_gid != 0
            or manifest_meta.st_nlink != 1
            or stat.S_IMODE(manifest_meta.st_mode) != 0o600
            or not 0 < manifest_meta.st_size <= limit
        ):
            return None
        descriptor = os.open(manifest_path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (manifest_meta.st_dev, manifest_meta.st_ino)
                or opened.st_uid != 0
                or opened.st_gid != 0
                or opened.st_nlink != 1
                or stat.S_IMODE(opened.st_mode) != 0o600
                or opened.st_size != manifest_meta.st_size
            ):
                return None
            digest = hashlib.sha256()
            pieces = bytearray()
            while chunk := os.read(descriptor, min(65536, limit + 1 - len(pieces))):
                digest.update(chunk)
                pieces.extend(chunk)
            if (len(pieces) != opened.st_size or os.fstat(descriptor).st_ctime_ns != opened.st_ctime_ns
                    or not os.path.samestat(opened, manifest_path.lstat())):
                return None
        finally:
            os.close(descriptor)
        manifest = json.loads(pieces.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    if (
        digest.hexdigest() != marker["fixture_manifest_sha256"]
        or not isinstance(manifest, dict)
        or manifest.get("runner_sha") != expected_runner_sha
        or manifest.get("app_target_sha") != target_sha
        or (private_ready and _private_ready_report_digest(
            run_root, expected_runner_sha, target_sha, manifest=manifest
        ) != marker["fixture_report_sha256"])
        or (lifecycle and (
            manifest.get("schema") != 2 or manifest.get("purpose") != "external_tournament_lifecycle"
            or manifest.get("run_id") != run_id or manifest.get("run_attempt") != run_attempt
            or manifest.get("input_handoff_sha256") != marker["input_handoff_sha256"]
            or attempt is None or manifest.get("marker") != attempt["marker"]
            or manifest.get("source_binding_sha256") != attempt.get("source_binding_sha256")
            or not isinstance(manifest.get("users"), list) or len(manifest["users"]) != 10_000
            or not isinstance(manifest.get("tournaments"), list) or len(manifest["tournaments"]) != 20
        ))
    ):
        return None
    return marker


def _lifecycle_lock_owner(setup: list[str]) -> tuple[int, int, int, int]:
    """Bind the exclusive retained lock and its live bash child to one attempt."""
    meta = Path(LOCK_PATH).lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_gid != 0
            or meta.st_nlink != 1 or stat.S_IMODE(meta.st_mode) != 0o600):
        raise RuntimeError("retained lock is unsafe")
    for line in Path("/proc/locks").read_text(encoding="ascii").splitlines():
        fields = line.split()
        if len(fields) < 6 or fields[1:4] != ["FLOCK", "ADVISORY", "WRITE"]:
            continue
        major, minor, inode = fields[5].split(":")
        if (os.makedev(int(major, 16), int(minor, 16)), int(inode)) != (meta.st_dev, meta.st_ino):
            continue
        pid = int(fields[4])
        proc = Path("/proc") / str(pid)
        expected = [next(iter(SCRIPT_PATHS)), *setup]
        if (proc.stat().st_uid != 0 or os.readlink(proc / "exe") != "/usr/bin/flock"
                or cmdline(pid)[-len(expected)-2:] != ["--close", LOCK_PATH, *expected]):
            break
        children = (proc / "task" / str(pid) / "children").read_text(encoding="ascii").split()
        if len(children) != 1:
            break
        child = int(children[0])
        child_proc = Path("/proc") / str(child)
        if (child_proc.stat().st_uid != 0 or os.readlink(child_proc / "exe") != "/usr/bin/bash"
                or cmdline(child)[1:] != expected):
            break
        ticks = _process_start_time(pid)
        child_ticks = _process_start_time(child)
        if ticks and child_ticks:
            return pid, ticks, child, child_ticks
    raise RuntimeError("no matching live retained lock holder")


def _finalize_lifecycle(arguments: list[str]) -> int:
    if (os.geteuid() != 0 or IS_ROOT_STAGED_HELPER or len(arguments) not in (4, 6)
            or SCRIPT_FILE != (ACTIVE_TOOLS_ROOT / SCRIPT_FILE.name).resolve(strict=True)):
        return 2
    source, run_id, attempt, handoff, *binding = arguments
    if (not re.fullmatch(r"[0-9a-f]{40}", source) or not RUN_ID_RE.fullmatch(run_id)
            or not re.fullmatch(r"[1-9][0-9]{0,8}", attempt)
            or not re.fullmatch(r"[0-9a-f]{64}", handoff)):
        return 2
    app = source
    if binding:
        if binding[0] != "--source-binding-base64" or not binding[1]:
            return 2
        from platform_noop_source_binding import validate_active_runtime_binding_argument
        app = validate_active_runtime_binding_argument(binding[1], expected_runner_sha=source)["app_target_sha"]
    if json.loads(Path(RELEASE_PATH).read_bytes()).get("source_git_commit") != app:
        return 2
    setup = [
        "RUN-PRODUCTION-TOURNAMENT-LIFECYCLE-10K", source, "20", run_id,
        LIFECYCLE_PROFILE, "20", "500", "false", *binding, "--run-attempt", attempt,
        "--input-handoff-sha256", handoff, "--fixture-kind", LIFECYCLE_KIND,
    ]
    owner = _lifecycle_lock_owner(setup)
    root = RUN_ROOT_BASE / f"gha-{run_id}"
    directory = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY)
    try:
        meta = os.fstat(directory)
        marker = _diagnostic_abort_binding(run_id, attempt, app, source)
        manifest_path = root / "external-vote" / "manifest.json"
        if (not marker or marker["fixture_kind"] != LIFECYCLE_KIND
                or marker["input_handoff_sha256"] != handoff
                or not stat.S_ISREG(manifest_path.lstat().st_mode)
                or meta.st_uid != 0 or meta.st_gid != 0 or stat.S_IMODE(meta.st_mode) != 0o700
                or not os.path.samestat(meta, root.lstat()) or _lifecycle_lock_owner(setup) != owner):
            return 2
        # O_EXCL makes even an identical repeated signal fail closed.
        fd = os.open(f"lifecycle-stop-{attempt}", os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                     | os.O_CLOEXEC | os.O_WRONLY, 0o600, dir_fd=directory)
        os.close(fd)
        os.fsync(directory)
    finally:
        os.close(directory)
    return 0


def _binding_matches_abort(
    binding: dict[str, object] | None,
    *,
    run_id: str,
    run_attempt: str,
    target_sha: str,
    expected_runner_sha: str | None = None,
) -> bool:
    expected_runner_sha = target_sha if expected_runner_sha is None else expected_runner_sha
    return bool(
        isinstance(binding, dict)
        and binding.get("external_run_id") == run_id
        and binding.get("external_run_attempt") == run_attempt
        and binding.get("source_sha") == expected_runner_sha
        and binding.get("app_target_sha") == target_sha
        and isinstance(binding.get("fixture_kind"), str)
        and binding["fixture_kind"] in ABORT_FIXTURE_KINDS
        and (binding["fixture_kind"] != PRIVATE_READY_KIND or (
            isinstance(binding.get("fixture_report_sha256"), str)
            and re.fullmatch(r"[a-f0-9]{64}", binding["fixture_report_sha256"]) is not None
        ))
        and isinstance(binding.get("input_handoff_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", str(binding.get("input_handoff_sha256")))
        is not None
        and isinstance(binding.get("fixture_manifest_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", str(binding.get("fixture_manifest_sha256")))
        is not None
    )


def _process_state(run_id: str) -> tuple[set[int], set[int], int, dict[int, int]]:
    """Return exact run-owned process roots/tree and count non-race proc read errors."""

    pids = all_process_ids()
    roots: set[int] = set()
    parents: dict[int, list[int]] = {}
    start_times: dict[int, int] = {}
    errors = 0
    for pid in pids:
        try:
            stat_before = Path(f"/proc/{pid}/stat").read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            errors += 1
            continue
        try:
            start_before = _start_ticks_from_stat(stat_before)
        except RuntimeError:
            errors += 1
            continue
        try:
            args_raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            errors += 1
            continue
        args = [part for part in args_raw.split(b"\0") if part]
        try:
            stat_after = Path(f"/proc/{pid}/stat").read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            errors += 1
            continue
        try:
            start_after = _start_ticks_from_stat(stat_after)
        except RuntimeError:
            errors += 1
            continue
        if start_before != start_after:
            errors += 1
            continue
        fields = stat_after[stat_after.rfind(b")") + 2 :].split()
        parents.setdefault(int(fields[1]), []).append(pid)
        start_times[pid] = start_after
        if _is_run_owned_process(args, run_id):
            roots.add(pid)
    tree = set(roots)
    pending = list(roots)
    while pending:
        parent = pending.pop()
        for child in parents.get(parent, ()):
            if child not in tree:
                tree.add(child)
                pending.append(child)
    return roots, tree, errors, {pid: start_times[pid] for pid in tree if pid in start_times}


def _retained_lock_is_clear() -> bool:
    path = Path(LOCK_PATH)
    try:
        before = path.lstat()
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != 0
            or before.st_gid != 0
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != 0o600
        ):
            return False
        descriptor = os.open(path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                return False
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return True
        finally:
            os.close(descriptor)
    except (BlockingIOError, OSError):
        return False


def _open_held_canonical_lock(path: str) -> int:
    """Acquire one existing production lock after validating its fixed inode."""

    lock_path = Path(path)
    parent = Path("/run/lock")
    try:
        parent_meta = parent.lstat()
        if (
            parent.is_symlink()
            or not stat.S_ISDIR(parent_meta.st_mode)
            or parent_meta.st_uid != 0
            or parent.resolve(strict=True) != parent
            or ((stat.S_IMODE(parent_meta.st_mode) & 0o022) and not (stat.S_IMODE(parent_meta.st_mode) & stat.S_ISVTX))
        ):
            raise RuntimeError("canonical lock directory is unsafe")
        before = lock_path.lstat()
        if (
            lock_path.parent != parent
            or not stat.S_ISREG(before.st_mode)
            or before.st_uid != 0
            or before.st_gid != 0
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != 0o600
        ):
            raise RuntimeError("canonical lock file is unsafe")
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
            or opened.st_uid != 0
            or opened.st_gid != 0
            or opened.st_nlink != 1
            or stat.S_IMODE(opened.st_mode) != 0o600
        ):
            raise RuntimeError("canonical lock identity changed")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        after = lock_path.lstat()
        if (
            (after.st_dev, after.st_ino, after.st_mode, after.st_uid, after.st_gid, after.st_nlink)
            != (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_uid, opened.st_gid, opened.st_nlink)
        ):
            raise RuntimeError("canonical lock identity changed after acquisition")
        return descriptor
    except BaseException:
        if "descriptor" in locals():
            os.close(descriptor)
        raise


def _acquire_recovery_lock_pair() -> tuple[int, int]:
    """Hold canonical release then retained-load locks through reconciliation."""

    release_descriptor = _open_held_canonical_lock(RELEASE_LOCK_PATH)
    try:
        retained_descriptor = _open_held_canonical_lock(LOCK_PATH)
    except BaseException:
        fcntl.flock(release_descriptor, fcntl.LOCK_UN)
        os.close(release_descriptor)
        raise
    return release_descriptor, retained_descriptor


def _close_recovery_lock_pair(descriptors: tuple[int, int]) -> None:
    for descriptor in reversed(descriptors):
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _reconcile_missing_supervisor_exit(
    *,
    args: argparse.Namespace,
    expected_runner_sha: str,
    binding_before: dict[str, object],
    roots_before: set[int],
    tree_before: set[int],
    scan_errors_before: int,
    terminal_controller: dict[str, object],
    termination_signals: list[str],
) -> dict[str, object]:
    """Prove exact run closure without inventing a missing supervisor status."""

    descriptors = _acquire_recovery_lock_pair()
    try:
        try:
            release_payload = Path(RELEASE_PATH).read_text(encoding="utf-8")
            release_sha = str(json.loads(release_payload).get("source_git_commit") or "")
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            raise RuntimeError("active production release metadata is unreadable under recovery locks") from exc
        if release_sha != args.target_sha:
            raise RuntimeError("active production release changed before missing-exit reconciliation")

        first_roots, first_tree, first_errors, _first_identities = _process_state(args.load_run_id)
        separation_started_ns = time.monotonic_ns()
        time.sleep(0.1)
        second_scan_started_ns = time.monotonic_ns()
        post_scan_separation_ms = (second_scan_started_ns - separation_started_ns) // 1_000_000
        second_roots, second_tree, second_errors, _second_identities = _process_state(args.load_run_id)
        binding_after = _diagnostic_abort_binding(
            args.load_run_id, args.load_run_attempt, args.target_sha, expected_runner_sha
        )
        if (
            not _binding_matches_abort(
                binding_after,
                run_id=args.load_run_id,
                run_attempt=args.load_run_attempt,
                target_sha=args.target_sha,
                expected_runner_sha=expected_runner_sha,
            )
            or binding_after != binding_before
            or first_errors != 0
            or second_errors != 0
            or first_roots
            or first_tree
            or second_roots
            or second_tree
            or not 100 <= post_scan_separation_ms <= 5000
            or _supervisor_exit_code(args.load_run_id) is not None
        ):
            raise RuntimeError("missing-exit exact load closure failed under recovery locks")

        return {
            "schema": 2,
            "status": "safe_for_exact_fixture_cleanup",
            "fixture_kind": binding_after["fixture_kind"],
            "external_run_id": args.load_run_id,
            "external_run_attempt": binding_after["external_run_attempt"],
            "source_sha": binding_after["source_sha"],
            "app_target_sha": binding_after["app_target_sha"],
            "input_handoff_sha256": binding_after["input_handoff_sha256"],
            "fixture_manifest_sha256": binding_after["fixture_manifest_sha256"],
            "remote_stage": (
                "run_owned_process_tree_stopped_without_exit_record"
                if roots_before
                else "run_owned_process_tree_already_absent_without_exit_record"
            ),
            "run_owned_process_selector": "fixed_script_paths_run_root_and_run_id",
            "run_owned_roots_before": len(roots_before),
            "run_owned_processes_before": len(tree_before),
            "run_owned_roots_after": 0,
            "run_owned_processes_after": 0,
            "run_owned_roots_after_scan_1": 0,
            "run_owned_processes_after_scan_1": 0,
            "run_owned_roots_after_scan_2": 0,
            "run_owned_processes_after_scan_2": 0,
            "post_abort_scan_count": 2,
            "post_scan_separation_ms": post_scan_separation_ms,
            "proc_read_errors": scan_errors_before + first_errors + second_errors,
            "supervisor_exit_record_present": False,
            "supervisor_exit_code": None,
            "termination_signals": termination_signals,
            "release_lock_held": True,
            "retained_lock_held": True,
            "recovery_lock_order": ["release", "retained"],
            "recovery_locks_held_through_scans_and_revalidation": True,
            "binding_revalidated": True,
            "active_release_sha": release_sha,
            "shared_lock_clear": True,
            "namespace_closed": False,
            "terminal_controller": terminal_controller,
            "recovery_workflow_sha": args.recovery_workflow_sha,
            "recovery_helper_sha256": args.recovery_helper_sha256,
        }
    finally:
        _close_recovery_lock_pair(descriptors)


def _terminal_controller(args: argparse.Namespace, expected_runner_sha: str) -> dict[str, object] | None:
    fields = (
        args.terminal_run_status,
        args.terminal_run_conclusion,
        args.terminal_run_workflow_id,
        args.terminal_run_head_sha,
        args.terminal_run_job_count,
        args.terminal_run_failure_job_count,
        args.terminal_run_projection_sha256,
    )
    if all(value is None for value in fields):
        return None
    if any(value is None for value in fields):
        raise SystemExit("exact terminal load controller evidence is incomplete")
    workflow_id = args.terminal_run_workflow_id
    job_count = args.terminal_run_job_count
    failure_count = args.terminal_run_failure_job_count
    if (
        args.terminal_run_status != "completed"
        or args.terminal_run_conclusion != "failure"
        or re.fullmatch(r"[1-9][0-9]{0,19}", workflow_id or "") is None
        or args.terminal_run_head_sha != expected_runner_sha
        or re.fullmatch(r"[1-9][0-9]{0,2}", job_count or "") is None
        or re.fullmatch(r"[1-9][0-9]{0,2}", failure_count or "") is None
        or int(job_count or "0") > 100
        or int(failure_count or "0") > int(job_count or "0")
        or re.fullmatch(r"[0-9a-f]{64}", args.terminal_run_projection_sha256 or "") is None
    ):
        raise SystemExit("exact terminal load controller evidence is invalid")
    return {
        "schema": 1,
        "repository": "StrayForest/old_sparky",
        "workflow_path": ".github/workflows/platform-production-external-load.yml",
        "event": "workflow_dispatch",
        "head_branch": "dev",
        "run_id": args.load_run_id,
        "run_attempt": args.load_run_attempt,
        "workflow_id": int(workflow_id),
        "status": args.terminal_run_status,
        "conclusion": args.terminal_run_conclusion,
        "head_sha": args.terminal_run_head_sha,
        "actor_matches_abort_dispatch": True,
        "jobs_complete": True,
        "job_count": int(job_count),
        "failure_job_count": int(failure_count),
        "projection_sha256": args.terminal_run_projection_sha256,
    }


def _supervisor_exit_code(run_id: str) -> int | None:
    directory = SUPERVISOR_EXPORT_BASE / f"{LOAD_PREFIX}{run_id}"
    name = "supervisor.exit"
    directory_fd = -1
    descriptor = -1
    try:
        artifact_identity = resolve_artifact_identity(require_root=True)
        expected_uid = artifact_identity.uid
        expected_gid = artifact_identity.gid
        parent = directory.lstat()
        if (
            not stat.S_ISDIR(parent.st_mode)
            or stat.S_ISLNK(parent.st_mode)
            or parent.st_uid != expected_uid
            or parent.st_gid != expected_gid
            or parent.st_nlink < 2
            or stat.S_IMODE(parent.st_mode) != 0o700
        ):
            return None
        directory_fd = os.open(
            directory,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
        try:
            opened_dir = os.fstat(directory_fd)
            if (
                not stat.S_ISDIR(opened_dir.st_mode)
                or (opened_dir.st_dev, opened_dir.st_ino)
                != (parent.st_dev, parent.st_ino)
                or opened_dir.st_uid != expected_uid
                or opened_dir.st_gid != expected_gid
                or opened_dir.st_nlink < 2
                or stat.S_IMODE(opened_dir.st_mode) != 0o700
            ):
                return None
            before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_uid != expected_uid
                or before.st_gid != expected_gid
                or stat.S_IMODE(before.st_mode) != 0o600
                or not 1 <= before.st_size <= 4
            ):
                return None
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                dir_fd=directory_fd,
            )
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
                or opened.st_uid != expected_uid
                or opened.st_gid != expected_gid
                or opened.st_nlink != 1
                or stat.S_IMODE(opened.st_mode) != 0o600
                or opened.st_size != before.st_size
                or opened.st_mtime_ns != before.st_mtime_ns
                or opened.st_ctime_ns != before.st_ctime_ns
            ):
                return None
            raw = os.read(descriptor, 5)
            after = os.fstat(descriptor)
            named_after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if (
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
                or (
                    named_after.st_dev, named_after.st_ino, named_after.st_size,
                    named_after.st_mode, named_after.st_uid, named_after.st_gid,
                    named_after.st_nlink, named_after.st_mtime_ns, named_after.st_ctime_ns,
                )
                != (
                    opened.st_dev, opened.st_ino, opened.st_size, opened.st_mode,
                    opened.st_uid, opened.st_gid, opened.st_nlink,
                    opened.st_mtime_ns, opened.st_ctime_ns,
                )
            ):
                return None
        finally:
            if descriptor >= 0:
                os.close(descriptor)
                descriptor = -1
            os.close(directory_fd)
            directory_fd = -1
        if re.fullmatch(rb"(?:0|[1-9][0-9]{0,2})\n", raw) is None:
            return None
        status = int(raw[:-1])
        return status if status <= 255 else None
    except (OSError, ExportCleanupError):
        return None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if directory_fd >= 0:
            os.close(directory_fd)


def export_abort_evidence(
    run_id: str, snapshot: str, *, abort_only: dict[str, object] | None = None
) -> Path:
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("load run id is invalid")
    run_root = RUN_ROOT_BASE / f"gha-{run_id}"
    export_dir = ABORT_EXPORT_BASE / f"old-sparky-production-retained-abort-{run_id}"
    if export_dir.exists() or export_dir.is_symlink():
        raise RuntimeError(f"abort evidence export already exists: {export_dir}")
    export_dir.mkdir(mode=0o700)
    os.chmod(export_dir, 0o700)

    snapshot_path = export_dir / "abort-process-tree.txt"
    snapshot_path.write_text(
        json.dumps(_safe_process_snapshot(snapshot), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.chmod(snapshot_path, 0o600)
    canonical_source = run_root / "canonical.log"
    canonical_destination = export_dir / "canonical.log"
    if canonical_source.is_file() and not canonical_source.is_symlink():
        # Old retained runs may predate the fixed canonical-log contract.
        # Re-summarize while the source is still private instead of copying
        # arbitrary process output into the abort export.
        sanitize_log_file(canonical_source, canonical_destination)
    else:
        canonical_destination.write_text(
            '{"schema":1,"status":"unavailable","line_count":0,"retained_line_count":0,"truncated":false,"class_counts":{"other":1},"route_class_counts":{"other":1},"status_counts":{}}\n',
            encoding="utf-8",
        )
    os.chmod(canonical_destination, 0o600)
    observer_sources = sorted(run_root.rglob("server-observability.json"))
    private_observer_sources = [
        path
        for path in observer_sources
        if path.is_file() and not path.is_symlink()
    ]
    observer_destination = export_dir / "server-observability.json"
    if private_observer_sources:
        # The private source may contain fixture/run bindings and process
        # identities used by the abort/cleanup owner. Never copy that source
        # into the export contract; project it while it is still private.
        _project_server_observability(private_observer_sources[0], observer_destination)
        # Abort has completed the identity-sensitive work. Remove the exact
        # private observer source (and the transport-specific copy when the
        # external fixture created one) after projection; cleanup no longer
        # needs process identities to delete the selected fixture.
        for private_source in private_observer_sources:
            private_source.unlink()
    else:
        _project_server_observability(
            Path("/dev/null"), observer_destination
        )
    os.chmod(observer_destination, 0o600)
    summary_sources = [run_root / "matrix-summary.json"]
    summary_sources.extend(sorted(run_root.glob("*/matrix-summary.json")))
    summary_source = next(
        (path for path in summary_sources if path.is_file() and not path.is_symlink()),
        None,
    )
    summary_destination = export_dir / "matrix-summary.json"
    if summary_source is not None:
        _safe_matrix_summary(summary_source, summary_destination)
    else:
        summary_destination.write_text(
            '{"schema":1,"passed":false,"control_account_preserved":false,"rows":[]}\n',
            encoding="utf-8",
        )
    os.chmod(summary_destination, 0o600)
    if abort_only is not None:
        abort_only_path = export_dir / "abort-only.json"
        abort_only_data = json.dumps(
            abort_only, ensure_ascii=True, sort_keys=True, separators=(",", ":")
        ).encode("ascii") + b"\n"
        descriptor = os.open(
            abort_only_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != 0
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
            ):
                raise RuntimeError("abort-only evidence file is unsafe")
            with os.fdopen(descriptor, "wb", closefd=False) as handle:
                handle.write(abort_only_data)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            os.close(descriptor)
    caller_uid = int(os.environ.get("SUDO_UID", "0"))
    caller_gid = int(os.environ.get("SUDO_GID", "0"))
    os.chown(export_dir, caller_uid, caller_gid)
    for path in export_dir.iterdir():
        os.chown(path, caller_uid, caller_gid)
    return export_dir


def main() -> int:
    args = parse_args()
    if os.geteuid() != 0:
        raise SystemExit("retained-load abort must run as root")
    if args.verify_no_active_run is not None:
        if (
            args.confirmation is not None
            or args.target_sha is not None
            or args.load_run_id is not None
            or args.load_run_attempt is not None
            or args.recovery_workflow_sha is not None
            or args.recovery_helper_sha256 is not None
            or args.expected_runner_sha is not None
            or args.terminal_run_status is not None
            or args.terminal_run_conclusion is not None
            or args.terminal_run_workflow_id is not None
            or args.terminal_run_head_sha is not None
            or args.terminal_run_job_count is not None
            or args.terminal_run_failure_job_count is not None
            or args.terminal_run_projection_sha256 is not None
            or RUN_ID_RE.fullmatch(args.verify_no_active_run) is None
        ):
            raise SystemExit("exact retained-load activity check input is invalid")
        roots, tree, scan_errors, _identities = _process_state(args.verify_no_active_run)
        if scan_errors or roots or tree:
            raise SystemExit("exact retained-load activity could not be excluded")
        print("RETAINED_LOAD_ACTIVITY_CHECK schema=1 status=clear")
        return 0
    if any(
        value is None
        for value in (
            args.confirmation,
            args.target_sha,
            args.load_run_id,
            args.load_run_attempt,
        )
    ):
        raise SystemExit("retained-load abort inputs are incomplete")
    if args.confirmation != CONFIRMATION:
        raise SystemExit("refusing abort without exact confirmation")
    if not re.fullmatch(r"[0-9a-f]{40}", args.target_sha):
        raise SystemExit("target_sha must be a lowercase 40-character commit SHA")
    expected_runner_sha = (
        args.target_sha
        if args.expected_runner_sha is None
        else args.expected_runner_sha
    )
    if not re.fullmatch(r"[0-9a-f]{40}", expected_runner_sha):
        raise SystemExit("expected runner SHA must be a lowercase 40-character commit SHA")
    if RUN_ID_RE.fullmatch(args.load_run_id) is None:
        raise SystemExit("load_run_id must be numeric")
    if re.fullmatch(r"[1-9][0-9]{0,8}", args.load_run_attempt) is None:
        raise SystemExit("load_run_attempt must be a positive decimal attempt")
    if (args.recovery_workflow_sha is None) != (args.recovery_helper_sha256 is None):
        raise SystemExit("source-bound recovery helper identity is incomplete")
    if args.recovery_workflow_sha is not None:
        if re.fullmatch(r"[0-9a-f]{40}", args.recovery_workflow_sha) is None:
            raise SystemExit("recovery workflow SHA is invalid")
        if re.fullmatch(r"[0-9a-f]{64}", args.recovery_helper_sha256 or "") is None:
            raise SystemExit("recovery helper digest is invalid")
        if IS_ROOT_STAGED_HELPER:
            try:
                helper_digest = hashlib.sha256(SCRIPT_FILE.read_bytes()).hexdigest()
            except OSError as exc:
                raise SystemExit("staged recovery helper is unavailable") from exc
            if helper_digest != args.recovery_helper_sha256:
                raise SystemExit("staged recovery helper digest mismatch")
    elif IS_ROOT_STAGED_HELPER:
        raise SystemExit("staged recovery helper identity is required")
    if IS_ROOT_STAGED_HELPER and args.expected_runner_sha is None:
        raise SystemExit("staged recovery helper requires the selected run's runner SHA")
    terminal_controller = _terminal_controller(args, expected_runner_sha)
    if terminal_controller is not None:
        if args.recovery_workflow_sha is None or args.recovery_helper_sha256 is None:
            raise SystemExit("terminal recovery evidence requires the staged source-bound helper")
        binding_before = _diagnostic_abort_binding(
            args.load_run_id, args.load_run_attempt, args.target_sha, expected_runner_sha
        )
        if not _binding_matches_abort(
            binding_before,
            run_id=args.load_run_id,
            run_attempt=args.load_run_attempt,
            target_sha=args.target_sha,
            expected_runner_sha=expected_runner_sha,
        ):
            raise SystemExit("terminal recovery marker is not bound to the exact load attempt")
    else:
        binding_before = None

    try:
        release_payload = Path(RELEASE_PATH).read_text(encoding="utf-8")
        release_sha = str(json.loads(release_payload).get("source_git_commit") or "")
    except (OSError, UnicodeError, ValueError) as exc:
        raise SystemExit("active production release metadata is unreadable") from exc
    if release_sha != args.target_sha:
        raise SystemExit("active production release does not match target_sha")

    roots, tree, scan_errors_before, identities_before = _process_state(args.load_run_id)
    kind = binding_before.get("fixture_kind") if binding_before else None
    lifecycle = kind == LIFECYCLE_KIND
    private_ready = kind == PRIVATE_READY_KIND
    requires_controller = kind in TERMINAL_FIXTURE_KINDS
    run_root = RUN_ROOT_BASE / f"gha-{args.load_run_id}"
    lifecycle_evidence = run_root / "lifecycle-attempt.json"
    commands = [cmdline(pid) for pid in roots]
    if lifecycle_evidence.exists() or lifecycle_evidence.is_symlink() or any(
        LIFECYCLE_KIND in command or LIFECYCLE_PROFILE in command for command in commands
    ):
        if not lifecycle or scan_errors_before or terminal_controller is None:
            raise SystemExit("lifecycle abort requires the exact terminal attempt and manifest")
    if roots and not private_ready:
        # Refuse an ordinary private run before any signal even if the caller
        # omitted terminal evidence or setup has not yet published its marker.
        marker = _closed_root_json(run_root / "diagnostic-abort-binding.json", maximum=4096)
        report = _closed_root_json(run_root / "external-vote" / "external-vote.json", maximum=1_048_576)
        meta = report.get("external_vote") if report else None
        if (
            (marker and marker.get("fixture_kind") == PRIVATE_READY_KIND)
            or (isinstance(meta, dict) and meta.get("fixture_kind") == "external_ready_private_v1")
            or any("--private-ready" in command or (
                "RUN-PRODUCTION-EXTERNAL-LOAD" in command and "external-vote" in command
                and "--fixture-schedule" not in command
            ) for command in commands)
        ):
            raise SystemExit("private Ready abort requires the exact terminal attempt and manifest")
    if requires_controller:
        if scan_errors_before or terminal_controller is None:
            raise SystemExit("retained abort terminal evidence is incomplete")
        for arguments in commands:
            if private_ready and (not arguments or any(path in arguments for path in SCRIPT_PATHS) and (
                "--run-attempt" not in arguments or "--input-handoff-sha256" not in arguments
                or "RUN-PRODUCTION-EXTERNAL-LOAD" not in arguments or "external-vote" not in arguments
                or "--fixture-schedule" in arguments
            )):
                raise SystemExit("private Ready supervisor arguments are incomplete")
            if "--run-attempt" in arguments:
                index = arguments.index("--run-attempt")
                if arguments.count("--run-attempt") != 1 or arguments[index + 1:index + 2] != [args.load_run_attempt]:
                    raise SystemExit("retained abort process belongs to a different attempt")
            if private_ready and "--input-handoff-sha256" in arguments:
                index = arguments.index("--input-handoff-sha256")
                if (arguments.count("--input-handoff-sha256") != 1
                        or arguments[index + 1:index + 2] != [binding_before["input_handoff_sha256"]]):
                    raise SystemExit("private Ready supervisor handoff differs")
    if not roots:
        # The exact supervisor may already be absent. Reconcile only the
        # current source/run/manifest binding, two fresh process scans, the
        # supervisor exit record, and the shared lock. Return the typed proof
        # over authenticated SSH stdout; never write root evidence into the
        # caller-owned /tmp export directory.
        time.sleep(0.1)
        roots_after, tree_after, scan_errors_after, _identities_after = _process_state(args.load_run_id)
        binding = _diagnostic_abort_binding(
            args.load_run_id, args.load_run_attempt, args.target_sha, expected_runner_sha
        )
        exit_code = _supervisor_exit_code(args.load_run_id)
        lock_clear = _retained_lock_is_clear()
        if (
            (binding is not None and binding.get("fixture_kind") in TERMINAL_FIXTURE_KINDS
             and binding != binding_before)
            or (requires_controller and binding_before != binding)
            or not _binding_matches_abort(
                binding,
                run_id=args.load_run_id,
                run_attempt=args.load_run_attempt,
                target_sha=args.target_sha,
                expected_runner_sha=expected_runner_sha,
            )
            or scan_errors_before != 0
            or scan_errors_after != 0
            or roots
            or tree
            or roots_after
            or tree_after
            or (exit_code is None and terminal_controller is None)
            or not lock_clear
        ):
            raise RuntimeError("exact retained-load abort reconciliation failed closed")
        if exit_code is None:
            assert terminal_controller is not None and binding_before is not None
            receipt = _reconcile_missing_supervisor_exit(
                args=args,
                expected_runner_sha=expected_runner_sha,
                binding_before=binding_before,
                roots_before=roots,
                tree_before=tree,
                scan_errors_before=scan_errors_before,
                terminal_controller=terminal_controller,
                termination_signals=[],
            )
            print("Exact terminal load attempt reconciled under both canonical locks; no exit status was recorded.")
            print(f"ABORT_ONLY_JSON={json.dumps(receipt, ensure_ascii=True, sort_keys=True, separators=(',', ':'))}")
            return 0
        abort_only = {
            **({"terminal_controller": terminal_controller} if requires_controller else {}),
            "schema": 1,
            "status": "safe_for_exact_fixture_cleanup",
            "fixture_kind": binding["fixture_kind"],
            "external_run_id": args.load_run_id,
            "external_run_attempt": binding["external_run_attempt"],
            "source_sha": binding["source_sha"],
            "app_target_sha": binding["app_target_sha"],
            "input_handoff_sha256": binding["input_handoff_sha256"],
            "fixture_manifest_sha256": binding["fixture_manifest_sha256"],
            "remote_stage": "supervisor_already_absent",
            "supervisor_selector": "fixed_script_paths_run_root_and_run_id",
            "supervisor_roots_before": 0,
            "supervisor_tree_before": 0,
            "supervisor_roots_after": 0,
            "supervisor_descendants_after": 0,
            "proc_read_errors": 0,
            "supervisor_exit_code": exit_code,
            "shared_lock_clear": True,
            "namespace_closed": False,
        }
        if args.recovery_workflow_sha is not None:
            abort_only["recovery_workflow_sha"] = args.recovery_workflow_sha
            abort_only["recovery_helper_sha256"] = args.recovery_helper_sha256
        receipt = json.dumps(
            abort_only, ensure_ascii=True, sort_keys=True, separators=(",", ":")
        )
        print("Exact prior abort reconciled; no matching run-owned process remains.")
        print(f"ABORT_ONLY_JSON={receipt}")
        return 0
    # Exact process identities are an in-memory abort capability.  Report
    # only bounded counts so even a caller that captures helper stdout cannot
    # turn it into a PID/process inventory.
    print(f"Exact run-owned roots matched: {len(roots)}")
    print(f"Exact process tree matched: {len(tree)} process(es)")
    snapshot = process_snapshot(tree)
    print("Exact process snapshot:")
    print(snapshot, end="" if snapshot.endswith("\n") else "\n")
    termination_signals = ["SIGTERM"]
    if requires_controller and binding_before != _diagnostic_abort_binding(
        args.load_run_id, args.load_run_attempt, args.target_sha, expected_runner_sha
    ):
        raise SystemExit("retained abort binding changed before signal")
    signal_tree(tree, identities_before, signal.SIGTERM)
    deadline = time.monotonic() + 30.0
    remaining = alive(tree)
    while remaining and time.monotonic() < deadline:
        time.sleep(0.25)
        remaining = alive(tree)
    if remaining:
        if private_ready and binding_before != _diagnostic_abort_binding(
            args.load_run_id, args.load_run_attempt, args.target_sha, expected_runner_sha
        ):
            raise SystemExit("private Ready abort binding changed before escalation")
        print(f"Escalating SIGKILL for exact remaining process(es): {len(remaining)}")
        termination_signals.append("SIGKILL")
        signal_tree(remaining, identities_before, signal.SIGKILL)
        time.sleep(0.5)
    remaining = alive(tree)
    if remaining:
        raise RuntimeError(
            f"exact retained-load processes remain: {len(remaining)}"
        )
    roots_after, tree_after, scan_errors_after, _identities_after = _process_state(args.load_run_id)
    if roots_after:
        raise RuntimeError("an exact retained-load supervisor still exists after abort")
    binding = _diagnostic_abort_binding(
        args.load_run_id, args.load_run_attempt, args.target_sha, expected_runner_sha
    )
    exit_code = _supervisor_exit_code(args.load_run_id)
    lock_clear = _retained_lock_is_clear()
    abort_only = None
    if binding_before != binding and (
        requires_controller or (binding is not None and binding.get("fixture_kind") in TERMINAL_FIXTURE_KINDS)
    ):
        raise RuntimeError("retained abort binding changed")
    if (
        exit_code is None
        and terminal_controller is not None
        and binding_before is not None
        and binding is not None
        and _binding_matches_abort(
            binding,
            run_id=args.load_run_id,
            run_attempt=args.load_run_attempt,
            target_sha=args.target_sha,
            expected_runner_sha=expected_runner_sha,
        )
        and scan_errors_before == 0
        and scan_errors_after == 0
        and not roots_after
        and not tree_after
    ):
        abort_only = _reconcile_missing_supervisor_exit(
            args=args,
            expected_runner_sha=expected_runner_sha,
            binding_before=binding_before,
            roots_before=roots,
            tree_before=tree,
            scan_errors_before=scan_errors_before,
            terminal_controller=terminal_controller,
            termination_signals=termination_signals,
        )
    elif (
        binding is not None
        and scan_errors_before == 0
        and scan_errors_after == 0
        and not roots_after
        and not tree_after
        and exit_code is not None
        and lock_clear
    ):
        abort_only = {
            "schema": 1,
            "status": "safe_for_exact_fixture_cleanup",
            "fixture_kind": binding["fixture_kind"],
            "external_run_id": args.load_run_id,
            "external_run_attempt": binding["external_run_attempt"],
            "source_sha": binding["source_sha"],
            "app_target_sha": binding["app_target_sha"],
            "input_handoff_sha256": binding["input_handoff_sha256"],
            "fixture_manifest_sha256": binding["fixture_manifest_sha256"],
            "remote_stage": "supervisor_terminated",
            **({"terminal_controller": terminal_controller} if requires_controller else {}),
            "supervisor_selector": "fixed_script_paths_run_root_and_run_id",
            "supervisor_roots_before": len(roots),
            "supervisor_tree_before": len(tree),
            "supervisor_roots_after": len(roots_after),
            "supervisor_descendants_after": 0,
            "proc_read_errors": scan_errors_before + scan_errors_after,
            "supervisor_exit_code": exit_code,
            "shared_lock_clear": True,
            "namespace_closed": False,
        }
        if args.recovery_workflow_sha is not None:
            abort_only["recovery_workflow_sha"] = args.recovery_workflow_sha
            abort_only["recovery_helper_sha256"] = args.recovery_helper_sha256
    export_dir = export_abort_evidence(args.load_run_id, snapshot, abort_only=abort_only)
    print(f"ABORT_EVIDENCE_EXPORT={export_dir}")
    if abort_only is None:
        print("RETAINED_LOAD_ABORT status=stopped_without_verified_cleanup_receipt")
        return 1
    print(f"ABORTED_PRODUCTION_RETAINED_LOAD={args.load_run_id}")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--finalize-tournament-lifecycle-v1"]:
        try:
            raise SystemExit(_finalize_lifecycle(sys.argv[2:]))
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            raise SystemExit("lifecycle supervisor signal refused") from None
    raise SystemExit(main())
