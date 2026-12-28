from __future__ import annotations

from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest

from tools import platform_install_nginx as installer
from tools import platform_nginx_public_gate as public_gate


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
SOURCE_VHOST = PLATFORM_ROOT / "deploy/nginx/deadlock-platform.conf"
SOURCE_SECURITY_HEADERS = PLATFORM_ROOT / "deploy/nginx/snippets/deadlock-platform-security-headers.conf"
HOME_PATH = "/api/v1/content/home"
HOME_POLICY = "public, max-age=300, stale-while-revalidate=900"


class CandidateNginxRenderedIntegrationTests(unittest.TestCase):
    """Run the C-rendered application vhost in an isolated real Nginx."""

    def test_rendered_candidate_routes_private_origin_and_public_gate(self) -> None:
        nginx = shutil.which("nginx")
        openssl = shutil.which("openssl")
        if nginx is None or openssl is None:
            self.fail("required nginx/openssl executable preflight should block this contour")

        with tempfile.TemporaryDirectory(prefix="candidate-nginx-rendered-") as temporary:
            root = Path(temporary).resolve()
            candidate = root / "releases" / "gha-123-1-aaaaaaaaaaaa"
            candidate.mkdir(parents=True)
            static = candidate / "apps/platform_web/.next/static"
            assets = candidate / "apps/platform_web/public/assets"
            static.mkdir(parents=True)
            assets.mkdir(parents=True)
            (static / "candidate.txt").write_text("candidate-static\n", encoding="ascii")
            (assets / "candidate.txt").write_text("candidate-asset\n", encoding="ascii")
            (root / "current").symlink_to(candidate, target_is_directory=True)

            certificate = root / "origin.pem"
            private_key = root / "origin.key"
            subprocess.run(
                [
                    openssl,
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(private_key),
                    "-out",
                    str(certificate),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=old-sparky.com",
                    "-addext",
                    "subjectAltName=DNS:old-sparky.com",
                ],
                check=True,
                capture_output=True,
                timeout=15,
            )

            api_server, api_thread, api_port = _start_upstream("api-candidate")
            web_server, web_thread, web_port = _start_upstream("web-candidate")
            for upstream, thread in ((api_server, api_thread), (web_server, web_thread)):
                self.addCleanup(upstream.server_close)
                self.addCleanup(thread.join, timeout=2)
                self.addCleanup(upstream.shutdown)
            http_port = _free_port()
            https_port = _free_port()
            private_port = _free_port()
            while len({http_port, https_port, private_port, api_port, web_port}) != 5:
                http_port, https_port, private_port = _free_port(), _free_port(), _free_port()

            gate_path = root / "snippets/oldsparky-public-gate.conf"
            security_path = root / "snippets/deadlock-platform-security-headers.conf"
            cloudflare_path = root / "cloudflare-real-ip.conf"
            proxy_params_path = root / "proxy_params"
            for path in (gate_path, security_path, cloudflare_path):
                path.parent.mkdir(parents=True, exist_ok=True)
            gate_path.write_bytes(public_gate.PUBLIC_GATE_CLOSED_BYTES)
            security_path.write_bytes(SOURCE_SECURITY_HEADERS.read_bytes())
            cloudflare_path.write_text("set_real_ip_from 127.0.0.1;\n", encoding="ascii")
            proxy_params_path.write_text("proxy_set_header Host $host;\n", encoding="ascii")

            rendered = installer.render_candidate_vhost(SOURCE_VHOST.read_bytes(), candidate)
            rendered_text = rendered.decode("utf-8")
            rendered_text = rendered_text.replace(
                "/etc/nginx/snippets/oldsparky-public-gate.conf", str(gate_path)
            )
            rendered_text = rendered_text.replace(
                "/etc/nginx/snippets/deadlock-platform-security-headers.conf", str(security_path)
            )
            rendered_text = rendered_text.replace(
                "/etc/nginx/cloudflare-real-ip.conf", str(cloudflare_path)
            )
            rendered_text = rendered_text.replace("/etc/nginx/proxy_params", str(proxy_params_path))
            rendered_text = rendered_text.replace(
                "/opt/oldsparky/platform/current", str(root / "current")
            )
            rendered_text = rendered_text.replace(
                "/opt/oldsparky/platform/shared/tls/old-sparky.com-origin.pem", str(certificate)
            )
            rendered_text = rendered_text.replace(
                "/opt/oldsparky/platform/shared/tls/old-sparky.com-origin.key", str(private_key)
            )
            rendered_text = rendered_text.replace("127.0.0.1:8010", f"127.0.0.1:{api_port}")
            rendered_text = rendered_text.replace("127.0.0.1:3000", f"127.0.0.1:{web_port}")
            rendered_text = rendered_text.replace("listen [::]:80 default_server;", "")
            rendered_text = rendered_text.replace("listen [::]:80;", "")
            rendered_text = rendered_text.replace("listen [::]:443 ssl http2 default_server;", "")
            rendered_text = rendered_text.replace(
                "listen 80 default_server;", f"listen 127.0.0.1:{http_port} default_server;"
            )
            rendered_text = rendered_text.replace("listen 80;", f"listen 127.0.0.1:{http_port};")
            rendered_text = rendered_text.replace(
                "listen 443 ssl http2 default_server;",
                f"listen 127.0.0.1:{https_port} ssl http2 default_server;",
            )
            rendered_text = rendered_text.replace(
                "listen 127.0.0.1:8443 ssl;", f"listen 127.0.0.1:{private_port} ssl;"
            )
            rendered_text = rendered_text.replace(
                "/var/log/nginx/platform-access.log", str(root / "access.log")
            )
            rendered_text = rendered_text.replace(
                "/var/log/nginx/platform-error.log", str(root / "vhost-error.log")
            )
            vhost = root / "deadlock-platform.conf"
            vhost.write_text(rendered_text, encoding="utf-8")

            mime_types = root / "mime.types"
            mime_types.write_text(
                "types { text/css css; application/javascript js; text/plain txt; text/html html; }\n",
                encoding="ascii",
            )
            for directory in ("client_temp", "proxy_temp", "fastcgi_temp", "uwsgi_temp", "scgi_temp"):
                (root / directory).mkdir()
            nginx_config = root / "nginx.conf"
            nginx_config.write_text(
                "\n".join(
                    (
                        "worker_processes 1;",
                        f"pid {root / 'nginx.pid'};",
                        f"error_log {root / 'error.log'} notice;",
                        "events { worker_connections 512; }",
                        "http {",
                        f"  include {mime_types};",
                        "  default_type application/octet-stream;",
                        f"  client_body_temp_path {root / 'client_temp'};",
                        f"  proxy_temp_path {root / 'proxy_temp'};",
                        f"  fastcgi_temp_path {root / 'fastcgi_temp'};",
                        f"  uwsgi_temp_path {root / 'uwsgi_temp'};",
                        f"  scgi_temp_path {root / 'scgi_temp'};",
                        f"  include {vhost};",
                        "}",
                        "",
                    )
                ),
                encoding="utf-8",
            )
            root.chmod(0o755)

            test_config = subprocess.run(
                [nginx, "-t", "-p", str(root), "-c", str(nginx_config)],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(test_config.returncode, 0, test_config.stderr)

            process = subprocess.Popen(
                [nginx, "-p", str(root), "-c", str(nginx_config), "-g", "daemon off;"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                _wait_for_listener(http_port, process)
                _wait_for_listener(https_port, process)
                _wait_for_listener(private_port, process)

                for path in ("/", HOME_PATH, "/api/v1/health/ready", "/_next/static/candidate.txt", "/robots.txt"):
                    status, headers, body = _https_request(https_port, path)
                    self.assertEqual(status, 503, (path, body))
                    self.assertIn(b"platform-origin-maintenance", body)
                    self.assertEqual(headers.get("cache-control"), "no-store")
                status, headers, body = _http_request(http_port, "/candidate")
                self.assertEqual((status, body), (503, b"platform-origin-maintenance"))
                self.assertEqual(headers.get("cache-control"), "no-store")
                self.assertEqual(headers.get("retry-after"), "60")

                status, headers, body = _https_request(private_port, "/")
                self.assertEqual((status, body), (200, b"web-candidate"))
                self.assertEqual(headers.get("x-content-type-options"), "nosniff")
                status, _, body = _https_request(private_port, "/api/v1/health/ready")
                self.assertEqual((status, body), (200, b"api-candidate"))
                status, _, body = _https_request(private_port, "/_next/static/candidate.txt")
                self.assertEqual((status, body), (200, b"candidate-static\n"), (root / "error.log").read_text(encoding="utf-8"))
                status, _, body = _https_request(private_port, "/assets/candidate.txt")
                self.assertEqual((status, body), (200, b"candidate-asset\n"))

                # During graceful reload the closed worker can still return 503
                # after the new worker has already served a successful probe.
                old_workers = public_gate._workers(process.pid)
                self.assertEqual(len(old_workers), 1)
                gate_path.write_bytes(public_gate.PUBLIC_GATE_OPEN_BYTES)
                subprocess.run(
                    [nginx, "-s", "reload", "-p", str(root), "-c", str(nginx_config)],
                    check=True,
                    capture_output=True,
                    timeout=10,
                )
                public_gate._wait_for_drain(old_workers, timeout=5)
                _wait_for_status(https_port, "/", 200, process)
                status, _, body = _wait_for_status(
                    https_port, "/api/v1/health/ready", 200, process
                )
                self.assertEqual((status, body), (200, b"api-candidate"))
                status, headers, body = _wait_for_status(
                    https_port, "/_next/static/candidate.txt", 200, process
                )
                self.assertEqual((status, body), (200, b"candidate-static\n"))
                self.assertEqual(headers.get("cache-control"), "public, max-age=31536000, immutable")
                status, headers, _ = _wait_for_status(
                    http_port, "/candidate", 301, process, request=_http_request
                )
                self.assertEqual(status, 301)
                self.assertEqual(headers.get("location"), "https://old-sparky.com/candidate")
                self.assertEqual(len(public_gate._workers(process.pid)), 1)
                self._assert_upstream_reuse(https_port)
                self._assert_home_cache_policy(https_port)
            finally:
                subprocess.run(
                    [nginx, "-s", "quit", "-p", str(root), "-c", str(nginx_config)],
                    check=False,
                    capture_output=True,
                    timeout=10,
                )
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=5)
                api_server.shutdown()
                web_server.shutdown()
                api_thread.join(timeout=2)
                web_thread.join(timeout=2)
                api_server.server_close()
                web_server.server_close()

    def _assert_upstream_reuse(self, port: int) -> None:
        # Each client opens its own TLS connection to the single Nginx worker.
        # The HTTP handler counts requests on one accepted upstream socket.
        for private_path, public_path, private_policy in (
            ("/api/v1/tournaments/mine", HOME_PATH, "no-store"),
            ("/tournaments", "/", "private, no-store"),
        ):
            with self.subTest(path=private_path):
                first_status, first, _ = _https_request(
                    port, private_path, headers={"Cookie": "fixture=1", "Connection": "close"}
                )
                next_status, second, _ = _https_request(port, public_path)
                self.assertEqual((first_status, next_status), (200, 200))
                self.assertEqual(first["cache-control"], private_policy)
                self.assertEqual(first["x-fixture-cookie"], "present")
                self.assertEqual(second["x-fixture-cookie"], "absent")
                self.assertEqual(first["x-fixture-peer-port"], second["x-fixture-peer-port"])
                self.assertEqual(int(first["x-fixture-sequence"]) + 1, int(second["x-fixture-sequence"]))
                for headers in (first, second):
                    self.assertEqual(headers["x-fixture-version"], "HTTP/1.1")
                    self.assertEqual(headers["x-fixture-connection"], "absent")

    def _assert_home_cache_policy(self, port: int) -> None:
        for method in ("GET", "HEAD"):
            status, headers, _ = _https_request(port, HOME_PATH, method=method)
            self.assertEqual(status, 200)
            self.assertEqual(headers["cache-control"], HOME_POLICY)
            self.assertEqual(headers["x-content-type-options"], "nosniff")

        for method, path, request_headers, expected_status in (
            ("GET", HOME_PATH + "?filter=test", {}, 200),
            ("GET", HOME_PATH + "/private", {}, 200),
            ("GET", HOME_PATH, {"Cookie": "fixture=1"}, 200),
            ("GET", HOME_PATH, {"Authorization": "Bearer fixture"}, 200),
            ("GET", HOME_PATH, {"X-CSRF-Token": "fixture"}, 200),
            ("POST", HOME_PATH, {}, 200),
            ("GET", HOME_PATH, {"X-Fixture-Response": "missing"}, 200),
            ("GET", HOME_PATH, {"X-Fixture-Response": "private"}, 200),
            ("GET", HOME_PATH, {"X-Fixture-Response": "conflict"}, 200),
            ("GET", HOME_PATH, {"X-Fixture-Response": "cookie"}, 200),
            ("GET", HOME_PATH, {"X-Fixture-Response": "csrf"}, 200),
            ("GET", HOME_PATH, {"X-Fixture-Response": "vary"}, 200),
            ("GET", HOME_PATH, {"X-Fixture-Response": "error"}, 503),
        ):
            with self.subTest(
                method=method, path=path, headers=tuple(request_headers),
                scenario=request_headers.get("X-Fixture-Response"),
            ):
                status, headers, _ = _https_request(port, path, method=method, headers=request_headers)
                self.assertEqual(status, expected_status)
                self.assertEqual(headers["cache-control"], "no-store")
                self.assertEqual(headers["x-content-type-options"], "nosniff")
                if request_headers.get("X-Fixture-Response") == "cookie":
                    self.assertEqual(headers["set-cookie"], "fixture=1")

    def test_wait_for_status_returns_the_accepted_response_without_repeating(self) -> None:
        responses = [
            (503, {"cache-control": "no-store"}, b"platform-origin-maintenance"),
            (
                200,
                {"cache-control": "public, max-age=31536000, immutable"},
                b"candidate-static\n",
            ),
        ]
        requests: list[tuple[int, str]] = []

        class RunningProcess:
            def poll(self) -> None:
                return None

        def request(port: int, path: str) -> tuple[int, dict[str, str], bytes]:
            requests.append((port, path))
            return responses.pop(0)

        accepted = _wait_for_status(
            18443,
            "/_next/static/candidate.txt",
            200,
            RunningProcess(),
            request=request,
        )

        self.assertEqual(
            accepted,
            (
                200,
                {"cache-control": "public, max-age=31536000, immutable"},
                b"candidate-static\n",
            ),
        )
        self.assertEqual(
            requests,
            [(18443, "/_next/static/candidate.txt")] * 2,
        )


class _UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    response_body = b""
    sequence = 0

    def do_GET(self) -> None:
        self.sequence += 1
        scenario = self.headers.get("X-Fixture-Response")
        self.send_response(503 if scenario == "error" else 200)
        self.send_header("X-Fixture-Sequence", str(self.sequence))
        self.send_header("X-Fixture-Peer-Port", str(self.client_address[1]))
        self.send_header("X-Fixture-Version", self.request_version)
        self.send_header("X-Fixture-Connection", self.headers.get("Connection", "absent"))
        self.send_header("X-Fixture-Cookie", "present" if "Cookie" in self.headers else "absent")
        if self.path.partition("?")[0] == HOME_PATH:
            if scenario != "missing":
                self.send_header("Cache-Control", "private, no-store" if scenario == "private" else HOME_POLICY)
            if scenario == "conflict":
                self.send_header("Cache-Control", "no-store")
            elif scenario == "cookie":
                self.send_header("Set-Cookie", "fixture=1")
            elif scenario == "csrf":
                self.send_header("X-CSRF-Token", "fixture")
            elif scenario == "vary":
                self.send_header("Vary", "Cookie")
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(self.response_body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(self.response_body)

    do_HEAD = do_GET
    do_POST = do_GET

    def log_message(self, *_args: object) -> None:
        pass


def _start_upstream(body: str) -> tuple[ThreadingHTTPServer, threading.Thread, int]:
    handler = type(f"{body.title()}Handler", (_UpstreamHandler,), {"response_body": body.encode("ascii")})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, int(server.server_address[1])


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_request(port: int, path: str) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", path, headers={"Host": "old-sparky.com"})
        response = connection.getresponse()
        body = response.read(64 * 1024)
        return response.status, {key.lower(): value for key, value in response.getheaders()}, body
    finally:
        connection.close()


def _https_request(
    port: int,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    raw = socket.create_connection(("127.0.0.1", port), timeout=3)
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    wrapped = context.wrap_socket(raw, server_hostname="old-sparky.com")
    connection = http.client.HTTPConnection("old-sparky.com", port, timeout=3)
    connection.sock = wrapped
    try:
        connection.request(method, path, headers={"Host": "old-sparky.com", **(headers or {})})
        response = connection.getresponse()
        body = response.read(64 * 1024)
        # Preserve every Cache-Control field so conflicting policies cannot be
        # masked by a last-value-wins conversion to a dictionary.
        fields = {name.lower(): ", ".join(response.headers.get_all(name)) for name in response.headers}
        return response.status, fields, body
    finally:
        connection.close()


def _wait_for_listener(port: int, process: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"isolated Nginx exited early with status {process.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"isolated Nginx did not bind loopback port {port}")


def _wait_for_status(
    port: int,
    path: str,
    expected: int,
    process: subprocess.Popen[str],
    *,
    request: Callable[[int, str], tuple[int, dict[str, str], bytes]] = _https_request,
) -> tuple[int, dict[str, str], bytes]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"isolated Nginx exited early with status {process.returncode}")
        try:
            response = request(port, path)
            status, _, _ = response
            if status == expected:
                return response
        except OSError:
            pass
        time.sleep(0.05)
    raise AssertionError(f"isolated Nginx did not return HTTP {expected} for {path}")


if __name__ == "__main__":
    unittest.main()
