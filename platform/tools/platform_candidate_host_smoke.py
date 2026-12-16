#!/usr/bin/env python3
"""Run bounded read-only production-config probes before opening the edge."""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import stat
import subprocess
import sys
from typing import Any


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SOURCE_RE = re.compile(r"^[0-9a-f]{40}$")
APP_DIR = Path("/opt/oldsparky/platform")
SHARED_DIR = APP_DIR / "shared"
TLS_CERT = SHARED_DIR / "tls" / "old-sparky.com-origin.pem"
SYSTEMD_DIR = Path("/etc/systemd/system")
MAX_RECEIPT_BYTES = 128 * 1024
PROFILER_ENV_NAMES = ("PLATFORM_READY_VOTE_CPU_PROFILE_DIR",)


class HostSmokeError(RuntimeError):
    pass


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_root_private(path: Path, *, mode: int = 0o600) -> bytes:
    try:
        metadata = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise HostSmokeError("required host proof input is unavailable") from exc
    if (not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != 0 or metadata.st_gid != 0
            or stat.S_IMODE(metadata.st_mode) != mode or metadata.st_nlink != 1
            or resolved != path or metadata.st_size > MAX_RECEIPT_BYTES):
        raise HostSmokeError("host proof input file identity is unsafe")
    raw = path.read_bytes()
    after = path.lstat()
    if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
            metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns):
        raise HostSmokeError("host proof input changed while reading")
    return raw


def _strict_json(raw: bytes) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=unique)
    except (UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise HostSmokeError("host proof input JSON is invalid") from exc
    if not isinstance(value, dict):
        raise HostSmokeError("host proof input JSON is not an object")
    return value


def _ensure_private_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
    except OSError as exc:
        raise HostSmokeError("host proof archive directory is unavailable") from exc
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or info.st_uid != 0 or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise HostSmokeError("host proof archive directory identity is unsafe")


def _write_content_addressed(path: Path, raw: bytes) -> None:
    _ensure_private_directory(path.parent)
    digest = _sha(raw)
    if path.name != f"{digest}.json":
        raise HostSmokeError("host proof archive path is not content addressed")
    temporary = path.parent / f".{digest}.{secrets.token_hex(8)}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o600)
            offset = 0
            while offset < len(raw):
                written = os.write(fd, raw[offset:])
                if written <= 0:
                    raise HostSmokeError("host proof archive write was incomplete")
                offset += written
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            # link() gives create-only publication: an existing digest path
            # is never replaced, and readers never see a partial archive.
            os.link(temporary, path, follow_symlinks=False)
        except FileExistsError:
            if _read_root_private(path) != raw:
                raise HostSmokeError("host proof archive digest path contains different bytes")
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _systemctl_properties(unit: str) -> dict[str, str]:
    requested = (
        "LoadState", "ActiveState", "SubState", "MainPID", "FragmentPath", "DropInPaths",
        "User", "Group", "WorkingDirectory", "ExecStart", "Environment", "EnvironmentFiles", "UnitFileState",
    )
    result = subprocess.run(
        ["/usr/bin/systemctl", "show", "--all", unit, "--no-pager",
         "--property=" + ",".join(requested)],
        capture_output=True, text=True, check=False, timeout=10,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
    )
    if result.returncode:
        raise HostSmokeError("required systemd unit state is unavailable")
    properties: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key not in requested or key in properties:
            raise HostSmokeError("systemd unit state is malformed")
        properties[key] = value
    missing = set(requested) - set(properties)
    if missing - {"EnvironmentFiles"}:
        raise HostSmokeError("systemd unit state is incomplete")
    properties.setdefault("EnvironmentFiles", "")
    return properties


def _environment_value(props: dict[str, str], name: str, expected: str) -> bool:
    """Require one exact systemd Environment assignment without exposing values."""
    assignments = props.get("Environment", "")
    if not isinstance(assignments, str):
        return False
    found = [token.partition("=") for token in assignments.split()
             if token.partition("=")[0] == name]
    return len(found) == 1 and found[0][1] == "=" and found[0][2] == expected


def _service_environment_valid(props: dict[str, str], expected: dict[str, str]) -> bool:
    return (
        props.get("EnvironmentFiles") in ("", "-", "[]")
        and all(_environment_value(props, name, value) for name, value in expected.items())
    )


def _service_unit_identity_valid(props: dict[str, str], owner: str) -> bool:
    return (
        props.get("LoadState") == "loaded"
        and props.get("ActiveState") == "active"
        and props.get("SubState") == "running"
        and props.get("User") == owner
        and props.get("Group") == owner
        and props.get("DropInPaths") in ("", "-", "[]")
        and props.get("WorkingDirectory") == str(APP_DIR / "current")
    )


def _process_environment_valid(environment: list[bytes], expected: dict[str, str]) -> bool:
    values: dict[str, list[bytes]] = {name: [] for name in expected}
    for raw in environment:
        key, separator, value = raw.partition(b"=")
        if not separator:
            continue
        try:
            name = key.decode("ascii")
        except UnicodeDecodeError:
            continue
        if name in values:
            values[name].append(value)
    return all(values[name] == [value.encode("ascii")] for name, value in expected.items())


def _service_process_cwd(candidate: Path, unit: str) -> Path:
    try:
        release = candidate.resolve(strict=True)
        metadata = candidate.lstat()
    except OSError as exc:
        raise HostSmokeError("candidate release directory is unavailable") from exc
    if (not candidate.is_absolute() or candidate != release
            or candidate.parent != APP_DIR / "releases"
            or not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode)
            or stat.S_IMODE(metadata.st_mode) & 0o022):
        raise HostSmokeError("candidate release directory identity is unsafe")
    if unit != "deadlock-web.service":
        return release
    parts = ("apps", "platform_web", ".next", "standalone")
    current = release
    for part in parts:
        current = current / part
        try:
            info = current.lstat()
        except OSError as exc:
            raise HostSmokeError("candidate web standalone directory is unavailable") from exc
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or info.st_uid != metadata.st_uid or info.st_gid != metadata.st_gid
                or stat.S_IMODE(info.st_mode) & 0o022):
            raise HostSmokeError("candidate web standalone directory identity is unsafe")
    server = current / "server.js"
    try:
        server_info = server.lstat()
    except OSError as exc:
        raise HostSmokeError("candidate web standalone entrypoint is unavailable") from exc
    if (not stat.S_ISREG(server_info.st_mode) or stat.S_ISLNK(server_info.st_mode)
            or server_info.st_uid != metadata.st_uid or server_info.st_gid != metadata.st_gid
            or stat.S_IMODE(server_info.st_mode) & 0o022):
        raise HostSmokeError("candidate web standalone entrypoint identity is unsafe")
    return current


def _validate_service_process_cwd(candidate: Path, unit: str, process_cwd: Path) -> None:
    if process_cwd != _service_process_cwd(candidate, unit):
        raise HostSmokeError("final production service process is not the candidate release")


def _service_identity(candidate: Path) -> tuple[dict[str, dict[str, str]], bool]:
    expected = {
        "deadlock-api.service": ("oldsparky-api", "tools/platform_run_api.sh", "api.env"),
        "deadlock-web.service": ("oldsparky-web", "tools/platform_run_web.sh", "web.env"),
        "deadlock-worker.service": ("oldsparky-worker", "tools/platform_run_worker.sh", "worker.env"),
    }
    records: dict[str, dict[str, str]] = {}
    profiler_clear = True
    for unit, (owner, entrypoint, env_name) in expected.items():
        props = _systemctl_properties(unit)
        if not _service_unit_identity_valid(props, owner):
            raise HostSmokeError("final production service configuration is not active")
        main_pid = props.get("MainPID", "")
        if not main_pid.isdecimal() or int(main_pid) <= 1:
            raise HostSmokeError("final production service process identity is invalid")
        try:
            process_cwd = Path(f"/proc/{main_pid}/cwd").resolve(strict=True)
            environment = Path(f"/proc/{main_pid}/environ").read_bytes().split(b"\0")
        except OSError as exc:
            raise HostSmokeError("final production service process is not inspectable") from exc
        _validate_service_process_cwd(candidate, unit, process_cwd)
        expected_env_file = str(SHARED_DIR / "env" / env_name)
        runtime_name = unit.removeprefix("deadlock-").removesuffix(".service")
        expected_environment = {
            "PLATFORM_ENV_FILE": expected_env_file,
            "PLATFORM_SHARED_DIR": str(SHARED_DIR),
            "PLATFORM_RUNTIME_SERVICE": runtime_name,
        }
        if unit == "deadlock-web.service":
            expected_environment["NODE_ENV"] = "production"
        if not _service_environment_valid(props, expected_environment):
            raise HostSmokeError("final production service environment file differs")
        if not _process_environment_valid(environment, expected_environment):
            raise HostSmokeError("final production service process environment differs")
        if entrypoint not in props.get("ExecStart", ""):
            raise HostSmokeError("final production service entrypoint differs")
        if unit == "deadlock-api.service":
            parsed = {}
            for raw in environment:
                key, separator, value = raw.partition(b"=")
                if separator and key.decode("ascii", errors="ignore") in PROFILER_ENV_NAMES:
                    parsed[key.decode("ascii")] = value
            if any(value.strip() for value in parsed.values()):
                profiler_clear = False
        records[unit] = {
            "active_state": props["ActiveState"],
            "sub_state": props["SubState"],
            "main_pid": main_pid,
            "working_directory": props["WorkingDirectory"],
            "entrypoint": entrypoint,
            "environment_file": expected_env_file,
        }
    if not profiler_clear:
        raise HostSmokeError("CPU profiler environment must be unset")
    return records, profiler_clear


def _api_root_response() -> tuple[int, bytes, dict[str, str]]:
    """Read the API's fixed root JSON directly, bypassing Nginx routing."""
    connection = http.client.HTTPConnection("127.0.0.1", 8010, timeout=5)
    try:
        connection.request("GET", "/", headers={"Host": "127.0.0.1", "Accept": "application/json"})
        response = connection.getresponse()
        headers = {key.lower(): value for key, value in response.getheaders()}
        if response.status != 200 or "application/json" not in headers.get("content-type", "").lower():
            raise HostSmokeError("candidate direct API root returned an unexpected response")
        body = response.read(16 * 1024 + 1)
        if len(body) > 16 * 1024:
            raise HostSmokeError("candidate direct API root exceeded its response bound")
        return response.status, body, headers
    finally:
        connection.close()


def _worker_ping(candidate: Path) -> bool:
    module_path = Path(__file__).resolve().with_name("platform_api_worker_service_recovery.py")
    try:
        recovery = runpy.run_path(str(module_path))
        worker_ready = recovery["_worker_ready"]
        # The routine performs a bounded exact-node Celery ping under the
        # dedicated worker identity and verifies the active local worker.
        result = worker_ready(APP_DIR, candidate, SYSTEMD_DIR)
    except (OSError, KeyError, subprocess.SubprocessError) as exc:
        raise HostSmokeError("final worker readiness probe failed") from exc
    if result != "passed":
        raise HostSmokeError("final worker did not answer the bounded Celery ping")
    return True


def _run_preopen_deploy_smoke(
    candidate: Path,
    gate_module: dict[str, Any],
    *,
    operation_id: str,
    source_sha: str,
    artifact_sha256: str,
    ci_receipt_sha256: str,
    expected_csp_mode: str,
    readiness_policy_sha256: str,
) -> dict[str, Any]:
    if expected_csp_mode != "enforce":
        raise HostSmokeError("pre-open deploy smoke requires enforced CSP")
    current = APP_DIR / "current"
    try:
        if current.resolve(strict=True) != candidate.resolve(strict=True):
            raise HostSmokeError("pre-open deploy smoke current pointer is not the candidate")
    except OSError as exc:
        raise HostSmokeError("pre-open deploy smoke current pointer is unavailable") from exc

    smoke_path = Path(__file__).resolve().with_name("platform_deploy_smoke.py")
    command = [
        sys.executable,
        "-I",
        "-B",
        str(smoke_path),
        "--app-dir",
        str(APP_DIR),
        "--env-file",
        str(SHARED_DIR / ".env.platform"),
        "--edge-origin",
        "https://old-sparky.com:8443",
        "--private-candidate-edge",
        "--expected-csp-mode",
        expected_csp_mode,
        "--json",
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            check=False,
            timeout=180,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostSmokeError("pre-open deploy smoke failed or timed out") from exc
    raw = result.stdout
    if result.returncode != 0 or len(raw) > 1024 * 1024:
        raise HostSmokeError("pre-open deploy smoke did not pass")
    payload = _strict_json(raw)
    if set(payload) != {"ok", "results"}:
        raise HostSmokeError("pre-open deploy smoke result schema is unexpected")
    results = payload.get("results")
    expected_ids = tuple(gate_module["PREOPEN_DEPLOY_SMOKE_CHECKS"])
    if payload.get("ok") is not True or not isinstance(results, list):
        raise HostSmokeError("pre-open deploy smoke result is malformed or failed")
    checks: dict[str, bool] = {}
    for item in results:
        if (
            not isinstance(item, dict)
            or set(item) != {"name", "ok", "detail"}
            or not isinstance(item.get("name"), str)
            or type(item.get("ok")) is not bool
            or not isinstance(item.get("detail"), (str, dict))
            or item["name"] in checks
        ):
            raise HostSmokeError("pre-open deploy smoke check identifiers are malformed")
        checks[item["name"]] = item["ok"]
    if set(checks) != set(expected_ids) or any(value is not True for value in checks.values()):
        raise HostSmokeError("pre-open deploy smoke check set is incomplete or failed")

    certificate = gate_module["_origin_certificate_der"]()
    return {
        "schema_version": gate_module["PREOPEN_DEPLOY_SMOKE_SCHEMA"],
        "kind": "platform-candidate-preopen-deploy-smoke",
        "status": "passed",
        "operation_id": operation_id,
        "candidate_release": str(candidate),
        "candidate_source_sha": source_sha,
        "candidate_artifact_sha256": artifact_sha256,
        "candidate_ci_receipt_sha256": ci_receipt_sha256,
        "expected_csp_mode": expected_csp_mode,
        "check_set_version": gate_module["PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION"],
        "check_ids": list(expected_ids),
        "checks": checks,
        "result_sha256": _sha(raw),
        "private_edge": {
            "scheme": "https",
            "host": "old-sparky.com",
            "connect_address": "127.0.0.1",
            "port": 8443,
            "tls_server_name": "old-sparky.com",
            "certificate_sha256": _sha(certificate),
            "readiness_policy_sha256": readiness_policy_sha256,
        },
    }


def _write_proof(path: Path, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    kind = payload.get("kind")
    operation_id = payload.get("operation_id")
    if kind == "platform-candidate-host-gate":
        archive_name = "candidate-host-evidence"
    elif kind == "platform-baseline-current-host-gate":
        archive_name = "baseline-current-host-evidence"
    else:
        raise HostSmokeError("host proof kind is unsupported")
    if not isinstance(operation_id, str) or re.fullmatch(r"[0-9a-f]{32}", operation_id) is None:
        raise HostSmokeError("host proof operation identity is invalid")
    if path.parent.name != "shared" or path != path.parent / (
        ".candidate-host-gate.json" if archive_name == "candidate-host-evidence"
        else ".baseline-current-host-gate.json"
    ):
        raise HostSmokeError("host proof output path is not canonical")

    if os.path.lexists(path):
        previous_raw = _read_root_private(path)
        previous_digest = _sha(previous_raw)
        archive_path = path.parent / archive_name / f"{previous_digest}.json"
        _write_content_addressed(archive_path, previous_raw)
        if previous_raw == raw:
            return

    # Publish both first writes and replacements atomically. If a prior
    # process died during a write, its canonical file was never visible.
    temporary = path.parent / f".{path.name}.{operation_id}.{secrets.token_hex(8)}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o600)
            offset = 0
            while offset < len(raw):
                written = os.write(fd, raw[offset:])
                if written <= 0:
                    raise HostSmokeError("host proof write was incomplete")
                offset += written
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def run(app_dir: Path, candidate: Path, transaction_path: Path, gate_path: Path,
        stage_path: Path, output: Path, *, expected_csp_mode: str = "enforce") -> dict[str, Any]:
    if os.geteuid() != 0:
        raise HostSmokeError("host smoke requires root")
    if app_dir != APP_DIR or candidate.parent != APP_DIR / "releases":
        raise HostSmokeError("host smoke path is not canonical")
    tx_raw = _read_root_private(transaction_path)
    gate_raw = _read_root_private(gate_path)
    stage_raw = _read_root_private(stage_path)
    tx = _strict_json(tx_raw)
    gate = _strict_json(gate_raw)
    stage = _strict_json(stage_raw)
    module_path = Path(__file__).resolve().with_name("platform_nginx_public_gate.py")
    gate_module = runpy.run_path(str(module_path))
    identity = gate_module["_transaction_candidate_identity"](tx)
    target, source_sha, artifact_sha, ci_receipt_sha = identity
    if candidate.resolve(strict=True) != Path(target) or not SOURCE_RE.fullmatch(source_sha) or not SHA256_RE.fullmatch(artifact_sha):
        raise HostSmokeError("host smoke candidate transaction identity differs")
    release_info = _strict_json((candidate / "RELEASE.json").read_bytes())
    if (release_info.get("release_slug") != candidate.name
            or release_info.get("source_git_commit") != source_sha):
        raise HostSmokeError("host smoke release identity differs")
    if gate.get("state") != "closed" or gate.get("operation_id") != stage.get("operation_id"):
        raise HostSmokeError("public maintenance gate is not durably closed")
    gate_digest = _sha(gate_raw)
    stage_digest = _sha(stage_raw)
    required_stage_keys = {
        "schema_version", "kind", "operation_id", "closed_receipt_sha256", "candidate_release",
        "candidate_source_sha", "candidate_artifact_sha256", "candidate_vhost_sha256",
        "candidate_ci_receipt_sha256",
        "candidate_source_vhost_sha256", "candidate_renderer_sha256",
        "candidate_nginx_dependencies_sha256", "candidate_static_sha256", "public_listener_inventory_sha256",
        "candidate_unit_config_sha256", "candidate_unit_config_policy",
    }
    if (set(stage) != required_stage_keys or stage.get("schema_version") != 2
            or stage.get("kind") != "platform-public-gate-stage"
            or stage.get("candidate_unit_config_policy") != gate_module["UNIT_CONFIG_POLICY"]
            or stage.get("closed_receipt_sha256") != gate_digest
            or stage.get("candidate_release") != str(candidate)
            or stage.get("candidate_source_sha") != source_sha
            or stage.get("candidate_artifact_sha256") != artifact_sha):
        raise HostSmokeError("public gate stage identity is invalid")
    if (stage.get("candidate_ci_receipt_sha256") != ci_receipt_sha
            or gate.get("candidate_ci_receipt_sha256") != ci_receipt_sha):
        raise HostSmokeError("public gate stage candidate acceptance identity is invalid")
    if tx.get("public_gate_stage_receipt_sha256") != stage_digest:
        raise HostSmokeError("transaction does not bind the exact stage receipt")
    if tx.get("public_gate_receipt_sha256") != gate_digest or tx.get("public_gate_operation_id") != gate.get("operation_id"):
        raise HostSmokeError("transaction does not bind the exact closed gate receipt")
    compatibility_digest = tx.get("baseline_compatibility_receipt_sha256")
    baseline_ci_digest = tx.get("baseline_ci_receipt_sha256")
    if (not isinstance(compatibility_digest, str) or not SHA256_RE.fullmatch(compatibility_digest)
            or gate.get("baseline_compatibility_receipt_sha256") != compatibility_digest
            or not isinstance(baseline_ci_digest, str) or not SHA256_RE.fullmatch(baseline_ci_digest)
            or gate.get("baseline_ci_receipt_sha256") != baseline_ci_digest):
        raise HostSmokeError("transaction does not bind the exact baseline compatibility receipt")

    certificate = gate_module["_origin_certificate_der"]()
    static_digest = gate_module["_static_tree_digest"](candidate)
    if static_digest != stage["candidate_static_sha256"]:
        raise HostSmokeError("candidate static tree changed after Nginx stage")
    candidate_vhost_sha, _dependencies_sha, rendered_vhost, _source_vhost_sha, _renderer_sha = (
        gate_module["_candidate_config_inputs"](candidate)
    )
    if candidate_vhost_sha != stage["candidate_vhost_sha256"]:
        raise HostSmokeError("rendered candidate Nginx config changed after stage")
    gate_module["_verify_candidate_configs_installed"](candidate, rendered_vhost)
    readiness_policy_sha256 = gate_module["_candidate_readiness_access_policy_digest"](
        rendered_vhost
    )
    api_live_status, api_live_body, api_live_headers = gate_module["_https_response"](
        "127.0.0.1", "/api/v1/health/live", certificate, port=8443)
    api_ready_status, api_ready_body, api_ready_headers = gate_module["_https_response"](
        "127.0.0.1", "/api/v1/health/ready", certificate, port=8443)
    api_root_status, api_root_body, api_root_headers = _api_root_response()
    web_status, web_body, web_headers = gate_module["_https_response"](
        "127.0.0.1", "/", certificate, port=8443)
    try:
        live = _strict_json(api_live_body)
        ready = _strict_json(api_ready_body)
        api_root = _strict_json(api_root_body)
    except HostSmokeError:
        raise
    if (api_live_status != 200 or live.get("status") != "ok" or live.get("service") != "deadlock-platform-api"
            or api_ready_status != 200 or ready.get("status") != "ok" or ready.get("service") != "deadlock-platform-api"
            or api_root_status != 200 or api_root.get("service") != "deadlock-platform-api"
            or api_root.get("status") != "ok" or api_root.get("api_prefix") != "/api/v1"):
        raise HostSmokeError("candidate API health/read-only root probes failed")
    if web_status != 200 or "text/html" not in web_headers.get("content-type", "").lower() or len(web_body) > 1024 * 1024:
        raise HostSmokeError("candidate web root bounded response failed")

    references = re.findall(rb"(?:src|href)=[\"'](/_next/static/[^\"'?#]+)", web_body)
    static_root = candidate / "apps/platform_web" / ".next" / "static"
    asset_verified = False
    for reference in references:
        try:
            relative = reference.decode("ascii").removeprefix("/_next/static/")
        except UnicodeDecodeError:
            continue
        if relative.startswith("/") or ".." in Path(relative).parts:
            continue
        asset_path = static_root / relative
        if not asset_path.is_file() or asset_path.is_symlink() or asset_path.stat().st_size > 1024 * 1024:
            continue
        status, payload, _headers = gate_module["_https_response"](
            "127.0.0.1", "/_next/static/" + relative, certificate, port=8443)
        if status == 200 and payload == asset_path.read_bytes():
            asset_verified = True
            break
    if not asset_verified:
        raise HostSmokeError("candidate static asset route does not match immutable bytes")

    services, profiler_unset = _service_identity(candidate)
    worker_ready = _worker_ping(candidate)
    systemd_state_module = runpy.run_path(str(Path(__file__).resolve().with_name("platform_release_systemd_state.py")))
    unit_config_digest = systemd_state_module["candidate_unit_config_digest"](
        APP_DIR, stable_policy="stable-config-v2", expected_release=candidate,
    )
    if not SHA256_RE.fullmatch(unit_config_digest) or unit_config_digest != stage["candidate_unit_config_sha256"]:
        raise HostSmokeError("final service configuration digest is invalid")
    if not worker_ready:
        raise HostSmokeError("candidate worker readiness failed")
    preopen_deploy_smoke = _run_preopen_deploy_smoke(
        candidate,
        gate_module,
        operation_id=gate["operation_id"],
        source_sha=source_sha,
        artifact_sha256=artifact_sha,
        ci_receipt_sha256=ci_receipt_sha,
        expected_csp_mode=expected_csp_mode,
        readiness_policy_sha256=readiness_policy_sha256,
    )
    proof = {
        "schema_version": gate_module["HOST_PROOF_SCHEMA"],
        "kind": "platform-candidate-host-gate",
        "status": "passed",
        "operation_id": gate["operation_id"],
        "gate_receipt_sha256": gate_digest,
        "candidate_release": str(candidate),
        "candidate_source_sha": source_sha,
        "candidate_artifact_sha256": artifact_sha,
        "candidate_ci_receipt_sha256": ci_receipt_sha,
        "current_before": gate.get("current_before"),
        "previous_before": gate.get("previous_before"),
        "checks": {name: True for name in gate_module["REQUIRED_HOST_CHECKS"]},
        "public_gate_stage_receipt_sha256": stage_digest,
        "candidate_vhost_sha256": stage["candidate_vhost_sha256"],
        "candidate_source_vhost_sha256": stage["candidate_source_vhost_sha256"],
        "candidate_renderer_sha256": stage["candidate_renderer_sha256"],
        "candidate_nginx_dependencies_sha256": stage["candidate_nginx_dependencies_sha256"],
        "candidate_static_sha256": stage["candidate_static_sha256"],
        "public_listener_inventory_sha256": stage["public_listener_inventory_sha256"],
        "candidate_unit_config_sha256": unit_config_digest,
        "candidate_unit_config_policy": stage["candidate_unit_config_policy"],
        "baseline_compatibility_receipt_sha256": compatibility_digest,
        "baseline_ci_receipt_sha256": baseline_ci_digest,
        "preopen_deploy_smoke": preopen_deploy_smoke,
        "preopen_deploy_smoke_sha256": gate_module["_sha256"](
            gate_module["_json_bytes"](preopen_deploy_smoke)
        ),
    }
    # These checks are established by the helper's strict stage procedure and
    # by the probes above; the only external writes are worker broker ping.
    if (api_live_status != 200 or api_ready_status != 200 or api_root_status != 200
            or web_status != 200 or not worker_ready or not profiler_unset):
        raise HostSmokeError("candidate host checks are incomplete")
    _write_proof(output, proof)
    return {"proof_sha256": _sha(_read_root_private(output)), "checks": proof["checks"]}


def run_baseline_current(app_dir: Path, transaction_path: Path, gate_path: Path, output: Path) -> dict[str, Any]:
    """Prove the unchanged E release is ready before reopening after pre-switch recovery."""
    if os.geteuid() != 0 or app_dir != APP_DIR:
        raise HostSmokeError("baseline-current smoke requires the canonical root-owned app")
    if output != app_dir / "shared" / ".baseline-current-host-gate.json":
        raise HostSmokeError("baseline-current proof path is not canonical")
    tx_raw = _read_root_private(transaction_path)
    gate_raw = _read_root_private(gate_path)
    tx, gate = _strict_json(tx_raw), _strict_json(gate_raw)
    if tx.get("operation") != "install" or tx.get("phase") != "baseline-current-restore-pending":
        raise HostSmokeError("baseline-current recovery is not at its typed pending phase")
    gate_digest = _sha(gate_raw)
    if (gate.get("state") != "closed" or gate.get("operation") != "install"
            or gate.get("operation_id") != tx.get("public_gate_operation_id")
            or tx.get("public_gate_receipt_sha256") != gate_digest
            or gate.get("baseline_ci_receipt_sha256") != tx.get("baseline_ci_receipt_sha256")
            or gate.get("baseline_compatibility_receipt_sha256") != tx.get("baseline_compatibility_receipt_sha256")):
        raise HostSmokeError("closed gate does not bind the saved E baseline")
    baseline = Path(str(tx.get("current_before")))
    if baseline.parent != APP_DIR / "releases" or not baseline.is_dir() or baseline.is_symlink():
        raise HostSmokeError("saved E release root is unavailable")
    transaction_module = runpy.run_path(str(Path(__file__).resolve().with_name("platform_release_transaction.py")))
    try:
        baseline_receipt, _candidate_receipt, _compatibility = transaction_module["_verify_saved_baseline_authority"](tx, APP_DIR)
    except Exception as exc:
        raise HostSmokeError("saved E acceptance and compatibility authority is invalid") from exc
    source_sha = str(baseline_receipt.get("source_sha"))
    artifact_sha = str(baseline_receipt.get("artifact_sha256"))
    ci_sha = str(tx.get("baseline_ci_receipt_sha256"))
    gate_module = runpy.run_path(str(Path(__file__).resolve().with_name("platform_nginx_public_gate.py")))
    expected_previous = Path(tx["previous_before"]) if tx.get("previous_before") else None
    if (gate_module["_pointer_target"](APP_DIR, "current") != baseline
            or gate_module["_pointer_target"](APP_DIR, "previous") != expected_previous):
        raise HostSmokeError("release pointers changed during baseline-current recovery")
    release_info = _strict_json((baseline / "RELEASE.json").read_bytes())
    if release_info.get("release_slug") != baseline.name or release_info.get("source_git_commit") != source_sha:
        raise HostSmokeError("saved E release manifest identity differs")
    if gate_module["_read_regular"](gate_module["PUBLIC_GATE_SNIPPET"], expected_owner=0)[0] != gate_module["PUBLIC_GATE_CLOSED_BYTES"]:
        raise HostSmokeError("public gate is not closed during baseline-current smoke")
    cert = gate_module["_origin_certificate_der"]()
    live_status, live_body, live_headers = gate_module["_https_response"]("127.0.0.1", "/api/v1/health/live", cert, port=8443)
    ready_status, ready_body, ready_headers = gate_module["_https_response"]("127.0.0.1", "/api/v1/health/ready", cert, port=8443)
    api_root_status, api_root_body, _api_root_headers = _api_root_response()
    web_status, web_body, web_headers = gate_module["_https_response"]("127.0.0.1", "/", cert, port=8443)
    try:
        live = _strict_json(live_body)
        ready = _strict_json(ready_body)
    except HostSmokeError:
        raise
    try:
        api_root = _strict_json(api_root_body)
    except HostSmokeError:
        raise
    if (live_status != 200 or live.get("status") != "ok" or ready_status != 200
            or ready.get("status") != "ok" or "application/json" not in live_headers.get("content-type", "").lower()
            or "application/json" not in ready_headers.get("content-type", "").lower()
            or api_root_status != 200 or api_root.get("service") != "deadlock-platform-api"
            or api_root.get("status") != "ok" or api_root.get("api_prefix") != "/api/v1"
            or web_status != 200 or "text/html" not in web_headers.get("content-type", "").lower()
            or len(web_body) > 1024 * 1024):
        raise HostSmokeError("saved E API/web readiness probes failed")
    static_digest = gate_module["_static_tree_digest"](baseline)
    references = re.findall(rb"(?:src|href)=[\"'](/_next/static/[^\"'?#]+)", web_body)
    static_root = baseline / "apps/platform_web" / ".next" / "static"
    asset_verified = False
    for reference in references:
        try:
            relative = reference.decode("ascii").removeprefix("/_next/static/")
        except UnicodeDecodeError:
            continue
        if relative.startswith("/") or ".." in Path(relative).parts:
            continue
        asset_path = static_root / relative
        if not asset_path.is_file() or asset_path.is_symlink() or asset_path.stat().st_size > 1024 * 1024:
            continue
        status, payload, _headers = gate_module["_https_response"](
            "127.0.0.1", "/_next/static/" + relative, cert, port=8443)
        if status == 200 and payload == asset_path.read_bytes():
            asset_verified = True
            break
    if not asset_verified:
        raise HostSmokeError("saved E static asset route does not match immutable bytes")
    services, profiler_clear = _service_identity(baseline)
    if _worker_ping(baseline) is not True or not profiler_clear:
        raise HostSmokeError("saved E worker or profiler check failed")
    timer = _systemctl_properties("deadlock-cloudflare-ips.timer")
    expected_timer_active = "active" if tx.get("timer_active_before") is True else "inactive"
    expected_timer_enabled = tx.get("timer_enabled_before")
    if (timer.get("ActiveState") != expected_timer_active
            or timer.get("UnitFileState") != expected_timer_enabled):
        raise HostSmokeError("saved E required timer state was not restored")
    unit_module = runpy.run_path(str(Path(__file__).resolve().with_name("platform_release_systemd_state.py")))
    unit_digest = unit_module["candidate_unit_config_digest"](APP_DIR)
    _vhost_sha, _dependency_sha, rendered_vhost, _source_sha, _renderer_sha = gate_module["_candidate_config_inputs"](baseline)
    gate_module["_verify_candidate_configs_installed"](baseline, rendered_vhost)
    gate_module["_run"]([gate_module["NGINX_BIN"], "-t"], timeout=30)
    config_digest, listener_inventory = gate_module["_check_config_dump"](maintenance=True, candidate=True)
    checks = {name: True for name in gate_module["REQUIRED_BASELINE_HOST_CHECKS"]}
    proof = {
        "schema_version": 1,
        "kind": "platform-baseline-current-host-gate",
        "status": "passed",
        "operation_id": gate.get("operation_id"),
        "gate_receipt_sha256": gate_digest,
        "transaction_sha256": _sha(tx_raw),
        "baseline_release": str(baseline),
        "baseline_source_sha": source_sha,
        "baseline_artifact_sha256": artifact_sha,
        "baseline_ci_receipt_sha256": ci_sha,
        "baseline_compatibility_receipt_sha256": tx.get("baseline_compatibility_receipt_sha256"),
        "candidate_ci_receipt_sha256": tx.get("candidate_ci_receipt_sha256"),
        "candidate_unit_config_sha256": unit_digest,
        "baseline_static_sha256": static_digest,
        "maintenance_config_sha256": config_digest,
        "public_listener_inventory_sha256": listener_inventory,
        "service_main_pids": {unit: value["main_pid"] for unit, value in services.items()},
        "baseline_timer_active": expected_timer_active,
        "baseline_timer_enabled": expected_timer_enabled,
        "checks": checks,
    }
    _write_proof(output, proof)
    return {"proof_sha256": _sha(_read_root_private(output)), "checks": checks}


def main() -> int:
    baseline_mode = sys.argv[1:2] == ["baseline-current"]
    parser = argparse.ArgumentParser(description=__doc__)
    if baseline_mode:
        parser.add_argument("mode")
    parser.add_argument("--app-dir", type=Path, required=True)
    if not baseline_mode:
        parser.add_argument("--candidate-release", type=Path, required=True)
        parser.add_argument("--stage-receipt", type=Path, required=True)
    parser.add_argument("--transaction-state", type=Path, required=True)
    parser.add_argument("--gate-receipt", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    if not baseline_mode:
        parser.add_argument("--expected-csp-mode", choices=("enforce",), default="enforce")
    args = parser.parse_args()
    try:
        if baseline_mode:
            result = run_baseline_current(args.app_dir, args.transaction_state, args.gate_receipt, args.output)
            print(json.dumps(result, sort_keys=True))
            return 0
        result = run(args.app_dir, args.candidate_release, args.transaction_state,
                     args.gate_receipt, args.stage_receipt, args.output,
                     expected_csp_mode=args.expected_csp_mode)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (HostSmokeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"candidate host smoke failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
