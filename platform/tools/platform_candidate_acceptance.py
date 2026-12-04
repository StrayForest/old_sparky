#!/usr/bin/env python3
"""Run full browser acceptance against the exact immutable release artifact.

This runner intentionally receives no production credentials.  It creates a
short-lived test database runtime, exposes it only on a private canonical TLS
origin, and emits a closed receipt after fixture cleanup has been proven.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit
import http.client


SHA_RE = re.compile(r"^[a-f0-9]{40}$")
HEX_RE = re.compile(r"^[a-f0-9]{64}$")
SLUG_RE = re.compile(r"^gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[a-f0-9]{12}$")
ORIGIN = "https://candidate.local.test:8443"
_PUBLIC_JOURNEYS = (
    "candidate:artifact-identity",
    "candidate:anonymous-public-routes",
    "candidate:public-content-rendering",
)
_PROJECTS = ("desktop-chromium", "pixel-5-chromium", "iphone-13-webkit")
REQUIRED_JOURNEYS = [
    f"{journey}@{project}"
    for project in _PROJECTS
    for journey in _PUBLIC_JOURNEYS
    ] + ["candidate:user-workflow@desktop-chromium"]
MAX_ARCHIVE_BYTES = 2_000_000_000
CANDIDATE_ERROR_REASONS = frozenset({
    "candidate_error",
    "postgres_service_id",
    "postgres_service_inspect",
    "postgres_service_state",
    "postgres_service_endpoint",
})


class CandidateError(RuntimeError):
    def __init__(self, message: str, *, reason_code: str = "candidate_error") -> None:
        super().__init__(message)
        self.reason_code = reason_code if reason_code in CANDIDATE_ERROR_REASONS else "candidate_error"


def _validate_baseline_runtime_proof_policy(
    workflow_mode: str,
    proof_digest: str,
    proof_required: str | None,
) -> None:
    if proof_required not in (None, "true", "false"):
        raise CandidateError("baseline runtime proof requirement is malformed")
    if proof_digest and not HEX_RE.fullmatch(proof_digest.removeprefix("sha256:")):
        raise CandidateError("baseline_runtime_proof_digest is malformed")
    if workflow_mode == "baseline-reconcile" and proof_required != "false" and not proof_digest:
        raise CandidateError("candidate release lacks required baseline runtime proof")


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _run(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int) -> None:
    result = subprocess.run(argv, cwd=cwd, env=env, timeout=timeout, check=False)
    if result.returncode:
        raise CandidateError(f"candidate command failed: {Path(argv[0]).name} ({result.returncode})")


def _sudo_python(script: str, data: bytes = b"") -> None:
    result = subprocess.run(
        ["sudo", "/usr/bin/python3", "-I", "-c", script],
        input=data,
        env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
        timeout=30,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode:
        raise CandidateError("candidate runner host setup failed")


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(descriptor, encoded)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class CandidateGateway(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, address: tuple[str, int], candidate_root: Path, api_port: int, web_port: int):
        self.candidate_root = candidate_root
        self.api_port = api_port
        self.web_port = web_port
        super().__init__(address, CandidateHandler)


class CandidateHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: CandidateGateway

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _handle(self) -> None:
        if self.headers.get("Host") != "candidate.local.test:8443":
            self.send_error(421)
            return
        parsed = urlsplit(self.path)
        if parsed.path == "/_candidate/identity":
            release_path = self.server.candidate_root / "RELEASE.json"
            release_info = json.loads(release_path.read_text(encoding="ascii"))
            body = json.dumps({
                "schema_version": 1,
                "source_sha": release_info["source_git_commit"],
                "release_slug": release_info["release_slug"],
                "release_json_sha256": _sha(release_path),
                "artifact_digest": os.environ["PLATFORM_CANDIDATE_ARCHIVE_SHA256"],
            }, sort_keys=True, separators=(",", ":")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        upstream_port = self.server.api_port if parsed.path.startswith("/api/") else self.server.web_port
        connection = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=30)
        headers = {key: value for key, value in self.headers.items()
                   if key.lower() not in {"host", "connection", "content-length", "transfer-encoding"}}
        headers.update({"Host": "candidate.local.test:8443", "X-Forwarded-Host": "candidate.local.test:8443",
                        "X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0 or size > 5_000_000:
                self.send_error(413)
                return
            body = self.rfile.read(size) if size else None
            connection.request(self.command, self.path, body=body, headers=headers)
            response = connection.getresponse()
            payload = response.read(16_000_001)
            if len(payload) > 16_000_000:
                self.send_error(502)
                return
            self.send_response(response.status, response.reason)
            for key, value in response.getheaders():
                if key.lower() not in {"connection", "transfer-encoding", "content-length", "server", "date"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
        except (OSError, http.client.HTTPException):
            if not self.wfile.closed:
                self.send_error(502)
        finally:
            connection.close()

    do_GET = _handle
    do_POST = _handle
    do_PATCH = _handle
    do_PUT = _handle
    do_DELETE = _handle
    do_OPTIONS = _handle


def _wait_http(url: str, *, timeout: float, env: dict[str, str]) -> None:
    import urllib.error
    import urllib.request
    deadline = time.monotonic() + timeout
    context = ssl.create_default_context()
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3, context=context) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(1)
    raise CandidateError(f"candidate readiness timed out: {urlsplit(url).path}")


def _host_alias() -> bytes:
    hosts = Path("/etc/hosts")
    original = hosts.read_bytes()
    text = original.decode("ascii")
    if any("candidate.local.test" in line.split("#", 1)[0] for line in text.splitlines()):
        raise CandidateError("candidate hostname already exists in /etc/hosts")
    _sudo_python(
        "import os, pathlib, tempfile; p=pathlib.Path('/etc/hosts'); old=p.read_bytes(); "
        "incoming=__import__('sys').stdin.buffer.read(); "
        "assert incoming == old; t=p.with_name('.hosts-candidate-'+str(os.getpid())); "
        "t.write_bytes(old + b'\\n127.0.0.1 candidate.local.test\\n'); os.chmod(t, 0o644); "
        "os.chown(t, 0, 0); os.replace(t, p)", original
    )
    return original


def _tls_certificate(directory: Path) -> Path:
    key = directory / "candidate.key"
    certificate = directory / "candidate.crt"
    _run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(key), "-out", str(certificate), "-subj", "/CN=candidate.local.test",
        "-addext", "subjectAltName=DNS:candidate.local.test",
        "-addext", "basicConstraints=critical,CA:TRUE",
    ], cwd=directory, env=os.environ.copy(), timeout=30)
    os.chmod(key, 0o600)
    trusted = Path("/usr/local/share/ca-certificates/oldsparky-candidate-local.crt")
    subprocess.run(["sudo", "install", "-o", "root", "-g", "root", "-m", "0644", str(certificate), str(trusted)],
                   check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["sudo", "update-ca-certificates"], check=True, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return certificate


def _install_candidate_ca_in_chromium_nss(certificate: Path, *, home: Path) -> Path:
    database = home / ".local" / "share" / "pki" / "nssdb"
    try:
        database.mkdir(parents=True, mode=0o700)
        os.chmod(database, 0o700)
        database_arg = f"sql:{database}"
        command_options = {
            "cwd": home,
            "env": {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C", "LC_ALL": "C"},
            "timeout": 30,
            "check": True,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        subprocess.run(
            ["certutil", "-N", "-d", database_arg, "--empty-password"],
            **command_options,
        )
        subprocess.run(
            ["certutil", "-A", "-d", database_arg, "-n", "OldSparky candidate local",
             "-t", "P,,", "-i", str(certificate)],
            **command_options,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError("candidate browser certificate trust setup failed") from exc
    return database


def _candidate_playwright_browsers_path(runner_temp: Path) -> str:
    configured = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
    if not configured:
        raise CandidateError("candidate browser cache path is unavailable")
    path = Path(configured)
    if not path.is_absolute():
        raise CandidateError("candidate browser cache path is invalid")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CandidateError("candidate browser cache directory is unavailable") from exc
    if (path != resolved or not resolved.is_dir() or runner_temp not in resolved.parents):
        raise CandidateError("candidate browser cache directory is outside runner temporary storage")
    return str(resolved)


def _candidate_browser_env(
    child_env: dict[str, str], report_path: Path, *, runner_temp: Path
) -> dict[str, str]:
    browser_env = dict(child_env)
    browser_env["PLAYWRIGHT_BROWSERS_PATH"] = _candidate_playwright_browsers_path(runner_temp)
    browser_env["NODE_USE_SYSTEM_CA"] = "1"
    browser_env["PLATFORM_CANDIDATE_REPORT"] = str(report_path)
    return browser_env


def _validate_report(path: Path, *, source_sha: str, release_slug: str, run_id: str,
                     fixture_receipt: Path, session_file: Path) -> tuple[dict[str, Any], str]:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        fixture = json.loads(fixture_receipt.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError("candidate report or cleanup receipt is unavailable") from exc
    expected = {"schema_version", "status", "source_sha", "release_slug", "run_id",
                "test_counts", "test_identity_sha256", "journeys", "cleanup_receipt_sha256",
                "public_fixture_manifest_sha256", "public_source_id"}
    if set(report) != expected or report.get("schema_version") != 1 or report.get("status") != "passed":
        raise CandidateError("candidate journey report schema or status failed")
    if report.get("source_sha") != source_sha or report.get("release_slug") != release_slug or report.get("run_id") != run_id:
        raise CandidateError("candidate journey report source identity differs")
    counts = report.get("test_counts")
    if (not isinstance(counts, dict) or set(counts) != {"total", "passed", "failed", "skipped", "flaky"}
            or counts != {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}
            or report.get("journeys") != REQUIRED_JOURNEYS
            or not HEX_RE.fullmatch(str(report.get("test_identity_sha256")))
            or not HEX_RE.fullmatch(str(report.get("public_fixture_manifest_sha256")))):
        raise CandidateError("candidate journey coverage is incomplete")
    if report.get("public_source_id") != "https://old-sparky.com/api/v1/content/patch-index":
        raise CandidateError("candidate public content source identity is invalid")
    if report.get("cleanup_receipt_sha256") != _sha(fixture_receipt):
        raise CandidateError("candidate cleanup receipt digest differs")
    if session_file.exists() or session_file.is_symlink():
        raise CandidateError("candidate fixture session material remains after cleanup")
    if (not isinstance(fixture, dict) or fixture.get("schema_version") != 1
            or fixture.get("source_sha") != source_sha or fixture.get("cleanup", {}).get("status") != "passed"
            or fixture.get("cleanup", {}).get("exact_created_rows_absent") is not True
            or fixture.get("cleanup", {}).get("session_file_absent") is not True):
        raise CandidateError("candidate fixture cleanup proof failed")
    return report, _sha(path)


def _acceptance_staging_paths(root: Path, release_slug: str) -> tuple[Path, Path]:
    archive_copy = root / f"{release_slug}.tar.gz"
    checksum = archive_copy.with_name(f"{archive_copy.name}.sha256")
    return archive_copy, checksum


def _candidate_test_database_url(test_password: str) -> str:
    return (
        "postgresql+asyncpg://platform_candidate:"
        f"{test_password}@127.0.0.1:5432/platformdb_test"
    )


def _candidate_postgres_server_address(service_id: str) -> str:
    if re.fullmatch(r"[a-f0-9]{64}", service_id) is None:
        raise CandidateError("candidate PostgreSQL service identity is malformed", reason_code="postgres_service_id")
    inspect_format = (
        '{{.Id}}{{"\\n"}}'
        '{{.State.Running}}{{range .NetworkSettings.Networks}}{{"\\n"}}'
        "{{.IPAddress}}{{end}}"
    )
    try:
        result = subprocess.run(
            ["docker", "inspect", "--format", inspect_format, service_id],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate PostgreSQL service identity is unavailable",
            reason_code="postgres_service_inspect",
        ) from exc
    if result.returncode != 0:
        raise CandidateError(
            "candidate PostgreSQL service identity is unavailable",
            reason_code="postgres_service_inspect",
        )
    rows = result.stdout.splitlines()
    if len(rows) < 2 or rows[0] != service_id or rows[1] != "true":
        raise CandidateError("candidate PostgreSQL service identity is invalid", reason_code="postgres_service_state")
    addresses = {row.strip() for row in rows[2:] if row.strip()}
    if len(addresses) != 1:
        raise CandidateError(
            "candidate PostgreSQL service endpoint is ambiguous",
            reason_code="postgres_service_endpoint",
        )
    try:
        address = ipaddress.ip_address(next(iter(addresses)))
    except ValueError as exc:
        raise CandidateError(
            "candidate PostgreSQL service endpoint is invalid",
            reason_code="postgres_service_endpoint",
        ) from exc
    rfc1918 = (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
    )
    if not isinstance(address, ipaddress.IPv4Address) or not any(address in network for network in rfc1918):
        raise CandidateError(
            "candidate PostgreSQL service endpoint is outside its private network",
            reason_code="postgres_service_endpoint",
        )
    return address.compressed


def _safe_candidate_error_line(error: Exception) -> str:
    if isinstance(error, CandidateError) and error.reason_code != "candidate_error":
        return f"candidate-acceptance: failed reason={error.reason_code}"
    return f"candidate-acceptance: failed ({type(error).__name__})"


def _validate_staged_release_artifact(
    *,
    root: Path,
    archive_copy: Path,
    checksum: Path,
    app: Path,
    validator: Path,
    release_slug: str,
    expected_source_sha: str,
    owner: int,
    group: int,
) -> None:
    try:
        subprocess.run(
            [
                "sudo", "chown", "root:root", str(root), str(archive_copy),
                str(checksum), str(app),
            ],
            check=True,
            timeout=30,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                "sudo",
                "/usr/bin/python3",
                "-I",
                str(validator),
                "--artifact", str(archive_copy), "--checksum", str(checksum),
                "--release-slug", release_slug, "--expected-source-commit", expected_source_sha,
            ],
            check=True,
            timeout=120,
        )
        subprocess.run(
            [
                "sudo",
                "/usr/bin/python3",
                "-I",
                str(validator),
                "--artifact", str(archive_copy), "--checksum", str(checksum),
                "--release-slug", release_slug, "--expected-source-commit", expected_source_sha,
                "--extract-to", str(app),
            ],
            check=True,
            timeout=180,
        )
    finally:
        try:
            subprocess.run(
                ["sudo", "chown", f"{owner}:{group}", str(root)],
                check=True,
                timeout=30,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            subprocess.run(
                ["sudo", "chown", "-R", f"{owner}:{group}", str(app)],
                check=True,
                timeout=120,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


def run_acceptance(args: argparse.Namespace) -> None:
    archive = args.release_archive.resolve(strict=True)
    if archive.stat().st_size > MAX_ARCHIVE_BYTES or _sha(archive) != args.archive_sha256:
        raise CandidateError("candidate archive digest or size is invalid")
    if not SHA_RE.fullmatch(args.expected_source_sha) or not SLUG_RE.fullmatch(args.release_slug):
        raise CandidateError("candidate release identity is malformed")
    postgres_service_id = os.environ.get("PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID", "")
    postgres_server_address = _candidate_postgres_server_address(postgres_service_id)
    runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    root = Path(tempfile.mkdtemp(prefix=".candidate-acceptance-work-", dir=runner_temp))
    os.chmod(root, 0o700)
    owner = os.geteuid()
    validator = Path(__file__).resolve().with_name("platform_validate_release_artifact.py")
    archive_copy, checksum = _acceptance_staging_paths(root, args.release_slug)
    checksum.write_text(f"{args.archive_sha256}  {archive_copy.name}\n", encoding="ascii")
    shutil.copyfile(archive, archive_copy)
    app = root / "app"
    app.mkdir(mode=0o700)
    try:
        _validate_staged_release_artifact(
            root=root,
            archive_copy=archive_copy,
            checksum=checksum,
            app=app,
            validator=validator,
            release_slug=args.release_slug,
            expected_source_sha=args.expected_source_sha,
            owner=owner,
            group=os.getegid(),
        )
    except Exception:
        shutil.rmtree(root)
        raise
    for path in (archive_copy, checksum):
        path.unlink()
    candidate = app / args.release_slug
    release_file = candidate / "RELEASE.json"
    metadata = json.loads(release_file.read_text(encoding="ascii"))
    if metadata.get("source_git_commit") != args.expected_source_sha or metadata.get("release_slug") != args.release_slug:
        raise CandidateError("candidate extracted manifest identity differs")
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        raise CandidateError("candidate archive is oversized")

    venv = root / "venv"
    _run([sys.executable, "-m", "venv", str(venv)], cwd=candidate, env=os.environ.copy(), timeout=60)
    _run([str(venv / "bin" / "pip"), "install", "--no-index", "--find-links", str(candidate / "wheelhouse"),
          "--requirement", str(candidate / "requirements-platform.freeze.txt")], cwd=candidate,
         env=os.environ.copy(), timeout=600)

    test_password = "candidate-ci-only-password"
    db_url = _candidate_test_database_url(test_password)
    redis_url = "redis://127.0.0.1:6379/15"
    run_id = f"{args.github_run_id}-{args.github_run_attempt}"
    fixture_dir = root / "public-fixture"
    manifest_path = fixture_dir / "manifest.json"
    report_path = root / "journeys.json"
    receipt_path = root / "fixture-cleanup.json"
    session_path = root / "session-state.json"
    child_env = {
        "PATH": f"{venv / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(root), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "PYTHONPATH": str(candidate),
        "PLATFORM_ROOT_DIR": str(candidate), "PLATFORM_APP_DIR": str(root),
        "PLATFORM_SHARED_DIR": str(root), "PLATFORM_PYTHON_BIN": str(venv / "bin" / "python"),
        "PLATFORM_NODE_BIN": shutil.which("node") or "/usr/bin/node",
        "PLATFORM_ENVIRONMENT": "test", "PLATFORM_LOG_LEVEL": "WARNING",
        "PLATFORM_DATABASE_URL": db_url, "PLATFORM_DB_SCHEMA": "platform",
        "PLATFORM_REDIS_URL": redis_url,
        "PLATFORM_CELERY_BROKER_URL": "redis://127.0.0.1:6379/14",
        "PLATFORM_CELERY_RESULT_BACKEND": "redis://127.0.0.1:6379/13",
        "PLATFORM_WEB_ORIGIN": ORIGIN, "PLATFORM_COOKIE_SECURE": "true",
        "PLATFORM_SECRET_KEY": secrets.token_urlsafe(48),
        "PLATFORM_SESSION_COOKIE_NAME": "__Host-platform_candidate_session",
        "PLATFORM_TURNSTILE_MODE": "off", "PLATFORM_CSRF_ENABLED": "true",
        "PLATFORM_AUTH_RATE_LIMIT_ENABLED": "false", "PLATFORM_PUBLIC_REGISTRATION_ENABLED": "false",
        "PLATFORM_API_HOST": "127.0.0.1", "PLATFORM_API_PORT": "8010",
        "PLATFORM_API_WORKERS": "1", "PLATFORM_API_FORWARDED_ALLOW_IPS": "127.0.0.1",
        "PLATFORM_WEB_BIND_HOST": "127.0.0.1", "PLATFORM_WEB_PORT": "3000",
        "PLATFORM_WEB_WORKERS": "1", "PLATFORM_API_INTERNAL_ORIGIN": "http://127.0.0.1:8010",
        "PLATFORM_WEB_SERVER_AUTH_TRANSPORT": "node", "PLATFORM_WEB_NEXT_COMPRESSION": "false",
        "PLATFORM_CANDIDATE_SOURCE_SHA": args.expected_source_sha,
        "PLATFORM_CANDIDATE_RUN_ID": run_id, "PLATFORM_CANDIDATE_ROOT": str(candidate),
        "PLATFORM_CANDIDATE_ORIGIN": ORIGIN,
        "PLATFORM_CANDIDATE_FIXTURE_RECEIPT": str(receipt_path),
        "PLATFORM_CANDIDATE_SESSION_FILE": str(session_path),
        "PLATFORM_CANDIDATE_REPORT": str(report_path),
        "PLATFORM_CANDIDATE_PUBLIC_FIXTURE_DIR": str(fixture_dir),
        "PLATFORM_CANDIDATE_PUBLIC_FIXTURE_MANIFEST": str(manifest_path),
        "PLATFORM_CANDIDATE_ARCHIVE_SHA256": args.archive_sha256,
    }
    fixture_env = dict(child_env)
    fixture_env["PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR"] = postgres_server_address
    processes: list[subprocess.Popen[bytes]] = []
    gateway: CandidateGateway | None = None
    fixture_setup_started = False
    fixture_cleanup_complete = False
    gateway_thread: threading.Thread | None = None
    hosts_original: bytes | None = None
    trusted_ca = Path("/usr/local/share/ca-certificates/oldsparky-candidate-local.crt")
    # The harness and Playwright contract come from the authenticated P
    # checkout that launched this job. The served API/web runtime remains the
    # exact archive selected above (E for --role baseline).
    fixture = Path(__file__).resolve().with_name("platform_candidate_qa_fixtures.py")
    browser_env = _candidate_browser_env(child_env, report_path, runner_temp=runner_temp)
    try:
        # Establish browser trust before migrations or candidate services start.
        # The certificate trust DB is scoped to this run's private HOME.
        hosts_original = _host_alias()
        cert = _tls_certificate(root)
        _install_candidate_ca_in_chromium_nss(cert, home=root)
        _run([str(venv / "bin" / "python"), "-m", "alembic", "upgrade", "head"], cwd=candidate,
             env=child_env, timeout=600)
        api = subprocess.Popen([str(candidate / "tools" / "platform_run_api.sh")], cwd=candidate,
                               env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        processes.append(api)
        web = subprocess.Popen([str(candidate / "tools" / "platform_run_web.sh")], cwd=candidate,
                               env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        processes.append(web)
        _wait_http("http://127.0.0.1:8010/api/v1/health/ready", timeout=90, env=child_env)
        _wait_http("http://127.0.0.1:3000/", timeout=90, env=child_env)
        gateway = CandidateGateway(("127.0.0.1", 8443), candidate, 8010, 3000)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, root / "candidate.key")
        def require_candidate_sni(_socket: ssl.SSLSocket, server_name: str | None, _context: ssl.SSLContext) -> None:
            if server_name != "candidate.local.test":
                raise ssl.SSLError("candidate TLS SNI identity mismatch")
        tls.set_servername_callback(require_candidate_sni)
        gateway.socket = tls.wrap_socket(gateway.socket, server_side=True)
        gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        gateway_thread.start()
        _wait_http(f"{ORIGIN}/_candidate/identity", timeout=15, env=child_env)

        _run([sys.executable, str(fixture), "fetch-public", "--output-dir", str(fixture_dir),
              "--manifest", str(manifest_path), "--expected-source-sha", args.expected_source_sha,
              "--run-id", run_id], cwd=candidate, env=fixture_env, timeout=120)
        fixture_setup_started = True
        _run([str(venv / "bin" / "python"), str(fixture), "prepare", "--marker", run_id,
              "--receipt", str(receipt_path)], cwd=candidate, env=fixture_env, timeout=120)
        web_dir = Path(__file__).resolve().parents[1] / "apps" / "platform_web"
        _run([str(web_dir / "node_modules" / ".bin" / "playwright"), "test", "--config",
              "tests/candidate-release/playwright.config.ts"], cwd=web_dir, env=browser_env, timeout=2400)
        _run([str(venv / "bin" / "python"), str(fixture), "cleanup", "--marker", run_id,
              "--receipt", str(receipt_path)], cwd=candidate, env=fixture_env, timeout=180)
        fixture_cleanup_complete = True
        _run([str(venv / "bin" / "python"), str(fixture), "finalize-report", "--receipt", str(receipt_path),
              "--report", str(report_path), "--expected-source-sha", args.expected_source_sha,
              "--expected-marker", run_id, "--session-file", str(session_path)], cwd=candidate,
             env=fixture_env, timeout=60)
        report, report_digest = _validate_report(report_path, source_sha=args.expected_source_sha,
                                                 release_slug=args.release_slug, run_id=run_id,
                                                 fixture_receipt=receipt_path, session_file=session_path)
        public_manifest_digest = _sha(manifest_path)
        receipt = {
            "schema_version": 1,
            "kind": "platform-candidate-acceptance",
            "status": "passed",
            "source_sha": args.expected_source_sha,
            "release_slug": args.release_slug,
            "artifact_sha256": args.archive_sha256,
            "outer_artifact_id": args.outer_artifact_id,
            "outer_artifact_digest": args.outer_artifact_digest,
            "workflow_run_id": args.github_run_id,
            "workflow_run_attempt": args.github_run_attempt,
            "classifier_run_id": args.classifier_run_id,
            "classifier_run_attempt": args.classifier_run_attempt,
            "security_provenance_digest": args.security_provenance_digest or None,
            "baseline_runtime_proof_digest": args.baseline_runtime_proof_digest or None,
            "public_source_id": report["public_source_id"],
            "public_fixture_manifest_sha256": public_manifest_digest,
            "journey_report_sha256": report_digest,
            "cleanup_receipt_sha256": _sha(receipt_path),
            "journeys": REQUIRED_JOURNEYS,
            "test_counts": report["test_counts"],
            "checks": {
                "artifact_identity": "passed", "isolated_database_migration": "passed",
                "candidate_api_and_web": "passed", "canonical_tls_and_sni": "passed",
                "candidate_static_assets": "passed", "public_patch_source": "passed",
                "public_icon_reachability": "passed", "authenticated_user_journeys": "passed",
                "fixture_cleanup": "passed",
            },
        }
        _write_private_json(args.receipt_output, receipt)
    finally:
        cleanup_errors: list[str] = []
        if fixture_setup_started and not fixture_cleanup_complete and receipt_path.exists():
            try:
                _run([str(venv / "bin" / "python"), str(fixture), "cleanup", "--marker", run_id,
                      "--receipt", str(receipt_path)], cwd=candidate, env=fixture_env, timeout=180)
            except Exception:
                cleanup_errors.append("fixture cleanup could not prove absence")
        if gateway:
            try:
                gateway.shutdown()
            except Exception:
                cleanup_errors.append("candidate gateway shutdown failed")
            try:
                gateway.server_close()
            except Exception:
                cleanup_errors.append("candidate gateway socket close failed")
        for process in reversed(processes):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=10)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        cleanup_errors.append("candidate service process did not exit")
                except Exception:
                    cleanup_errors.append("candidate service process cleanup failed")
        for secret in (session_path,):
            try:
                secret.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                cleanup_errors.append("candidate session secret cleanup failed")
        if hosts_original is not None:
            try:
                _sudo_python(
                    "import os, pathlib; p=pathlib.Path('/etc/hosts'); incoming=__import__('sys').stdin.buffer.read(); "
                    "t=p.with_name('.hosts-candidate-restore-'+str(os.getpid())); t.write_bytes(incoming); "
                    "os.chmod(t, 0o644); os.chown(t, 0, 0); os.replace(t, p)", hosts_original
                )
            except Exception:
                cleanup_errors.append("candidate hosts alias restoration failed")
        try:
            subprocess.run(["sudo", "rm", "-f", "--", str(trusted_ca)], check=True, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["sudo", "update-ca-certificates"], check=True, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            cleanup_errors.append("candidate CA cleanup failed")
        shutil.rmtree(root, ignore_errors=True)
        if cleanup_errors:
            raise CandidateError("candidate acceptance cleanup failed: " + "; ".join(cleanup_errors))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--release-slug", required=True)
    parser.add_argument("--expected-source-sha", required=True)
    parser.add_argument("--workflow-mode", choices=("deploy", "recovery-deploy", "baseline-reconcile"), required=True)
    parser.add_argument("--outer-artifact-id", required=True)
    parser.add_argument("--outer-artifact-digest", required=True)
    parser.add_argument("--github-run-id", required=True)
    parser.add_argument("--github-run-attempt", required=True)
    parser.add_argument("--classifier-run-id", required=True)
    parser.add_argument("--classifier-run-attempt", required=True)
    parser.add_argument("--security-provenance-digest", required=True)
    parser.add_argument("--baseline-runtime-proof-digest", required=True)
    parser.add_argument("--baseline-runtime-proof-required", choices=("true", "false"), default=None)
    parser.add_argument("--role", choices=("target", "baseline"), default="target")
    parser.add_argument("--receipt-output", type=Path, required=True)
    args = parser.parse_args()
    try:
        for field in ("archive_sha256", "outer_artifact_digest"):
            if not HEX_RE.fullmatch(getattr(args, field).removeprefix("sha256:")):
                raise CandidateError(f"{field} is malformed")
        if args.security_provenance_digest and not HEX_RE.fullmatch(args.security_provenance_digest.removeprefix("sha256:")):
            raise CandidateError("security_provenance_digest is malformed")
        _validate_baseline_runtime_proof_policy(
            args.workflow_mode,
            args.baseline_runtime_proof_digest,
            args.baseline_runtime_proof_required,
        )
        if args.workflow_mode in {"deploy", "recovery-deploy"} and not args.security_provenance_digest:
            raise CandidateError("candidate release lacks exact security provenance")
        if not args.receipt_output.is_absolute() or args.receipt_output.exists() or args.receipt_output.is_symlink():
            raise CandidateError("candidate receipt output must be absolute and fresh")
        run_acceptance(args)
        return 0
    except (CandidateError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        print(_safe_candidate_error_line(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
