from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import httpx


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tools" / "platform_deploy_smoke.py"
SPEC = importlib.util.spec_from_file_location("platform_deploy_smoke", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

NONCE = "MDEyMzQ1Njc4OWFiY2RlZg=="


def document_headers(mode: str, nonce: str = NONCE) -> dict[str, str]:
    headers = dict(MODULE.EXPECTED_COMMON_SECURITY_HEADERS)
    headers["Content-Type"] = "text/html; charset=utf-8"
    headers[MODULE.CSP_HEADER_BY_MODE[mode]] = MODULE.EXPECTED_CSP_POLICY_TEMPLATE.format(
        nonce=nonce
    )
    headers["Reporting-Endpoints"] = MODULE.EXPECTED_REPORTING_ENDPOINTS
    return headers


def document_html(nonce: str = NONCE) -> str:
    return (
        "<!doctype html><html><head>"
        f'<style nonce="{nonce}">body{{display:block}}</style>'
        "</head><body>Old Sparky Arena"
        f'<script nonce="{nonce}">self.__next_f=[]</script>'
        '<script src="/_next/static/chunks/app.js"></script>'
        "</body></html>"
    )


class PlatformDeploySmokeTests(unittest.TestCase):
    def test_standalone_cache_smoke_checks_service_dac_and_systemd_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app_dir = Path(temporary)
            current_target = app_dir / "release"
            cache = current_target / MODULE.WEB_RUNTIME_CACHE_RELATIVE
            cache.mkdir(parents=True, mode=0o750)
            cache.chmod(0o750)
            metadata = cache.stat()
            account = mock.Mock(pw_uid=metadata.st_uid, pw_gid=metadata.st_gid)

            def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                if command[0] == "runuser":
                    return subprocess.CompletedProcess(command, 0, "", "")
                return subprocess.CompletedProcess(
                    command,
                    0,
                    f"ReadWritePaths={app_dir / 'current' / MODULE.WEB_RUNTIME_CACHE_RELATIVE}\n",
                    "",
                )

            with (
                mock.patch.object(MODULE.pwd, "getpwnam", return_value=account),
                mock.patch.object(MODULE.subprocess, "run", side_effect=fake_run),
            ):
                result = MODULE.check_web_runtime_cache(app_dir, current_target)

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["name"], "release_standalone_cache_sandbox")
        self.assertEqual(result["detail"]["mode"], oct(0o750))
        self.assertTrue(result["detail"]["web_user_write"])
        self.assertTrue(result["detail"]["systemd_allowlisted"])

    def test_expected_csp_mode_is_required(self) -> None:
        # The required option belongs to the deploy-smoke CLI, not to the
        # catalog runner.  Keep the negative parser assertion quiet when this
        # tool-contract test is launched through platform_test_runner.py.
        with mock.patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit):
                MODULE.parse_args([])
        for mode in MODULE.CSP_HEADER_BY_MODE:
            self.assertEqual(
                MODULE.parse_args(["--expected-csp-mode", mode]).expected_csp_mode,
                mode,
            )

    def test_loopback_tls_can_use_domain_host_header(self) -> None:
        args = MODULE.parse_args(
            [
                "--expected-csp-mode",
                "enforce",
                "--edge-origin",
                "https://127.0.0.1",
                "--edge-host",
                "old-sparky.com",
                "--edge-insecure-loopback",
            ]
        )

        MODULE.validate_edge_options(args)

        self.assertEqual(args.edge_host, "old-sparky.com")
        self.assertTrue(args.edge_insecure_loopback)
        self.assertTrue(MODULE.edge_origin_is_loopback(args.edge_origin))

    def test_public_edge_keeps_health_endpoint_private(self) -> None:
        self.assertFalse(MODULE.edge_origin_is_loopback("https://old-sparky.com"))
        self.assertTrue(MODULE.edge_origin_is_loopback("http://localhost"))

        private = MODULE.parse_args([
            "--expected-csp-mode", "enforce", "--edge-origin",
            "https://old-sparky.com:8443", "--private-candidate-edge",
        ])
        MODULE.validate_edge_options(private)
        for options in (
            ["--edge-origin", "https://127.0.0.1:8443"],
            ["--edge-origin", "https://old-sparky.com:8443", "--edge-host", "attacker.invalid"],
            ["--edge-origin", "https://old-sparky.com:8443", "--edge-insecure-loopback"],
        ):
            args = MODULE.parse_args(["--expected-csp-mode", "enforce", "--private-candidate-edge", *options])
            with self.subTest(options=options), self.assertRaises(ValueError):
                MODULE.validate_edge_options(args)

        certificate = b"pinned-test-certificate"
        exchange_calls: list[tuple[object, ...]] = []

        def fake_exchange(address: str, route: str, expected: bytes, **kwargs: object):
            exchange_calls.append((address, route, expected, kwargs))
            return 204, b"", [("Content-Type", "application/json")]

        helpers = {
            "_https_exchange": fake_exchange,
            "_origin_certificate_der": lambda: certificate,
        }
        with mock.patch.object(MODULE.runpy, "run_path", return_value=helpers):
            transport = MODULE._PinnedCandidateEdgeTransport()
            response = MODULE.asyncio.run(
                transport.handle_async_request(
                    httpx.Request("GET", "https://old-sparky.com:8443/api/v1/health/ready")
                )
            )
            self.assertEqual(response.status_code, 204)
            self.assertEqual(exchange_calls[0][:3], ("127.0.0.1", "/api/v1/health/ready", certificate))
            self.assertEqual(exchange_calls[0][3], {
                "port": 8443, "method": "GET", "request_headers": {}, "body": b"",
            })
            body = b'{"csp-report":{}}'
            post = httpx.Request(
                "POST",
                "https://old-sparky.com:8443/api/v1/security/csp-report",
                content=body,
                headers={"Content-Type": "application/csp-report"},
            )
            MODULE.asyncio.run(transport.handle_async_request(post))
            self.assertEqual(exchange_calls[1][3], {
                "port": 8443,
                "method": "POST",
                "request_headers": {"Content-Type": "application/csp-report"},
                "body": body,
            })
            for origin in (
                "https://attacker.invalid:8443/",
                "https://user:password@old-sparky.com:8443/",
                "https://user@old-sparky.com:8443/",
                "https://:password@old-sparky.com:8443/",
            ):
                with self.subTest(origin=origin), self.assertRaisesRegex(
                    ValueError, "noncanonical origin"
                ):
                    MODULE.asyncio.run(
                        transport.handle_async_request(httpx.Request("GET", origin))
                    )
            self.assertEqual(len(exchange_calls), 2)

        monitor = MODULE.parse_args([
            "--expected-csp-mode", "enforce", "--edge-origin",
            "https://old-sparky.com", "--edge-monitor-only",
        ])
        MODULE.validate_edge_options(monitor)
        requests: list[str] = []
        original_async_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request.method)
            return httpx.Response(200, request=request)

        def client_factory(**kwargs: object) -> httpx.AsyncClient:
            return original_async_client(
                transport=httpx.MockTransport(handler),
                timeout=kwargs["timeout"],
                follow_redirects=kwargs["follow_redirects"],
                trust_env=kwargs["trust_env"],
            )

        async def get_only_probe(client: httpx.AsyncClient, name: str, url: str, **_: object) -> dict[str, object]:
            await client.get(url)
            return {"name": name, "ok": True}

        # Exported functions retain their implementation module's globals.
        with (
            mock.patch.object(
                MODULE._IMPLEMENTATION.httpx,
                "AsyncClient",
                side_effect=client_factory,
            ),
            mock.patch.object(
                MODULE._IMPLEMENTATION, "check_http_json", side_effect=get_only_probe
            ),
            mock.patch.object(
                MODULE._IMPLEMENTATION, "check_http_document", side_effect=get_only_probe
            ),
            mock.patch.object(
                MODULE._IMPLEMENTATION, "check_next_css_asset", side_effect=get_only_probe
            ),
            mock.patch.object(
                MODULE._IMPLEMENTATION,
                "check_http_security_headers",
                side_effect=get_only_probe,
            ),
            mock.patch.object(
                MODULE._IMPLEMENTATION,
                "check_csp_nonce_rotation",
                side_effect=get_only_probe,
            ),
            mock.patch.object(
                MODULE._IMPLEMENTATION,
                "check_csp_report_endpoint",
                side_effect=AssertionError("monitor cannot POST"),
            ),
        ):
            results = MODULE.asyncio.run(MODULE.run_edge_monitor(monitor))

        self.assertEqual({item["name"] for item in results}, set(MODULE.EDGE_MONITOR_REQUIRED_CHECKS))
        self.assertEqual(len(results), len(MODULE.EDGE_MONITOR_REQUIRED_CHECKS))
        self.assertTrue(requests)
        self.assertEqual(set(requests), {"GET"})

        monitor_results = [{"name": "edge_api_ready", "ok": True, "detail": {}}]
        with (
            mock.patch.object(
                MODULE._IMPLEMENTATION,
                "parse_args",
                return_value=monitor,
            ) as parse_args,
            mock.patch.object(MODULE._IMPLEMENTATION, "validate_edge_options"),
            mock.patch.object(
                MODULE._IMPLEMENTATION,
                "run_edge_monitor",
                new=mock.AsyncMock(return_value=monitor_results),
            ),
            mock.patch.object(
                MODULE._IMPLEMENTATION, "_emit_results", return_value=0
            ) as emit,
            mock.patch.object(
                MODULE,
                "load_env",
                side_effect=AssertionError("monitor cannot load runtime env"),
            ) as load_env,
            mock.patch.object(
                MODULE._IMPLEMENTATION,
                "check_db",
                side_effect=AssertionError("monitor cannot query the database"),
            ) as check_db,
            mock.patch.object(
                MODULE._IMPLEMENTATION,
                "check_csp_report_endpoint",
                side_effect=AssertionError("monitor cannot POST"),
            ) as report_post,
        ):
            self.assertEqual(MODULE.asyncio.run(MODULE.main()), 0)
        parse_args.assert_called_once_with()
        emit.assert_called_once_with(monitor, monitor_results)
        load_env.assert_not_called()
        check_db.assert_not_called()
        report_post.assert_not_called()

    def test_remote_origin_cannot_disable_tls_verification(self) -> None:
        args = MODULE.parse_args(
            [
                "--expected-csp-mode",
                "enforce",
                "--edge-origin",
                "https://old-sparky.com",
                "--edge-insecure-loopback",
            ]
        )

        with self.assertRaisesRegex(ValueError, "only for a literal loopback"):
            MODULE.validate_edge_options(args)

    def test_host_header_rejects_header_injection(self) -> None:
        args = MODULE.parse_args(
            [
                "--expected-csp-mode",
                "enforce",
                "--edge-host",
                "old-sparky.com\r\nX-Test: unsafe",
            ]
        )

        with self.assertRaisesRegex(ValueError, "valid ASCII hostname"):
            MODULE.validate_edge_options(args)

    def test_common_security_headers_are_accepted(self) -> None:
        self.assertEqual(
            MODULE.common_security_header_errors(
                {
                    name.lower(): value
                    for name, value in MODULE.EXPECTED_COMMON_SECURITY_HEADERS.items()
                }
            ),
            [],
        )

    def test_smoke_contract_matches_nginx_common_header_snippet(self) -> None:
        snippet_path = (
            SCRIPT_PATH.parents[1]
            / "deploy/nginx/snippets/deadlock-platform-security-headers.conf"
        )
        actual_headers: dict[str, str] = {}
        for line in snippet_path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            match = MODULE.re.fullmatch(
                r'add_header (?P<name>\S+) "(?P<value>.*)" always;',
                line,
            )
            self.assertIsNotNone(match)
            assert match is not None
            actual_headers[match.group("name")] = match.group("value")

        self.assertEqual(actual_headers, MODULE.EXPECTED_COMMON_SECURITY_HEADERS)

    def test_exact_report_only_and_enforced_document_policies_are_accepted(self) -> None:
        for mode in MODULE.CSP_HEADER_BY_MODE:
            with self.subTest(mode=mode):
                self.assertEqual(
                    MODULE.document_csp_header_errors(
                        document_headers(mode), document_html(), mode
                    ),
                    [],
                )

    def test_production_csp_sources_are_exact(self) -> None:
        policy = MODULE.EXPECTED_CSP_POLICY_TEMPLATE.format(nonce=NONCE)
        directives = dict(
            directive.split(" ", 1)
            for directive in policy.split("; ")
        )

        self.assertEqual(
            directives["script-src"],
            f"'nonce-{NONCE}' 'strict-dynamic'",
        )
        self.assertEqual(directives["script-src-attr"], "'none'")
        self.assertEqual(directives["style-src"], f"'self' 'nonce-{NONCE}'")
        self.assertEqual(directives["style-src-attr"], "'none'")
        self.assertEqual(directives["default-src"], "'none'")
        self.assertEqual(directives["base-uri"], "'none'")
        self.assertEqual(directives["object-src"], "'none'")
        self.assertEqual(directives["frame-ancestors"], "'none'")
        self.assertEqual(directives["form-action"], "'self'")
        self.assertEqual(
            directives["img-src"],
            "'self' blob: https://cdn.old-sparky.com https://steamstore-a.akamaihd.net "
            "https://clan.fastly.steamstatic.com https://deadlock.io "
            "https://assets-bucket.deadlock-api.com https://i2.ytimg.com https://i3.ytimg.com",
        )
        self.assertEqual(directives["connect-src"], "'self'")
        self.assertEqual(directives["frame-src"], "https://challenges.cloudflare.com")

    def test_rollback_policy_requires_exact_release_and_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary)
            self.assertFalse(MODULE.is_rollback_baseline(app))
            target = app / "releases" / MODULE.ROLLBACK_SLUG
            target.mkdir(parents=True)
            (app / "current").symlink_to(target)
            (app / "shared").mkdir()
            release = {"release_slug": target.name, "source_git_commit": MODULE.ROLLBACK_SOURCE}
            tx = {
                "operation": "rollback",
                "public_gate_target_source_sha": MODULE.ROLLBACK_SOURCE,
                "public_gate_target_release": str(target),
            }
            metadata = target / "RELEASE.json"
            operation = app / "shared/.release-operation.json"
            metadata.write_text(json.dumps(release))
            operation.write_text(json.dumps(tx))
            self.assertTrue(MODULE.is_rollback_baseline(app))
            for key, value in (
                ("operation", "install"),
                ("public_gate_target_source_sha", "a" * 40),
                ("public_gate_target_release", str(app / "other")),
            ):
                operation.write_text(json.dumps({**tx, key: value}))
                with self.subTest(key=key), self.assertRaises(ValueError):
                    MODULE.is_rollback_baseline(app)
            operation.write_text(json.dumps(tx))
            metadata.write_text(json.dumps({**release, "source_git_commit": "a" * 40}))
            with self.assertRaises(ValueError):
                MODULE.is_rollback_baseline(app)
            metadata.write_text(json.dumps(release))
            recovery = {"operation": "install", "phase": "recovery-restored", "current_before": str(target)}
            operation.write_text(json.dumps(recovery))
            self.assertTrue(MODULE.is_rollback_baseline(app))
            for key, value in (("current_before", str(app / "other")), ("phase", "services-restarted")):
                operation.write_text(json.dumps({**recovery, key: value}))
                with self.subTest(key=key), self.assertRaises(ValueError):
                    MODULE.is_rollback_baseline(app)

    def test_document_rejects_retired_script_and_mixed_rollback_policy(self) -> None:
        src = "https://example.invalid/adsbygoogle.js"
        script = f'<script async src="{src}"></script>'
        headers = document_headers("enforce")
        for root in (False, True):
            self.assertIn(
                "unexpected advertising script",
                MODULE.document_csp_header_errors(headers, script, "enforce", root_document=root),
            )
        self.assertIn(
            "style tags without document nonce: 1",
            MODULE.document_csp_header_errors(headers, "<style>body{display:block}</style>", "enforce"),
        )

        def rollback_errors(html: str) -> list[str]:
            return MODULE.document_csp_header_errors(
                headers, html, "enforce", rollback_baseline=True, root_document=True
            )

        self.assertIn("unexpected CSP policy", rollback_errors(script))
        template = MODULE.EXPECTED_CSP_POLICY_TEMPLATE.replace("connect-src 'self'", "connect-src 'none'")
        headers["Content-Security-Policy"] = template.format(nonce=NONCE)
        with mock.patch.multiple(
            MODULE._IMPLEMENTATION,
            ROLLBACK_CSP_SHA256=hashlib.sha256(template.encode()).hexdigest(),
            ROLLBACK_SCRIPT_SHA256=hashlib.sha256(src.encode()).hexdigest(),
        ):
            self.assertEqual(rollback_errors(script), [])
            for html in ("", script + script, script.replace("example", "other")):
                self.assertIn("unexpected rollback root script", rollback_errors(html))
            self.assertIn(
                "unexpected CSP policy",
                MODULE.document_csp_header_errors(headers, document_html(), "enforce"),
            )

    def test_document_policy_rejects_wrong_mode_unsafe_source_and_short_nonce(self) -> None:
        headers = document_headers("report-only", "c2hvcnQ=")
        headers["Content-Security-Policy-Report-Only"] += " script-src 'unsafe-inline'"
        headers["Content-Security-Policy"] = "default-src 'none'"

        errors = MODULE.document_csp_header_errors(
            headers,
            '<script style="color:red" onclick="alert(1)">alert(1)</script>',
            "report-only",
        )

        self.assertIn("unexpected Content-Security-Policy", errors)
        self.assertIn("CSP nonce has less than 128 bits of encoded entropy", errors)
        self.assertIn("unexpected CSP policy", errors)
        self.assertIn("inline scripts without document nonce: 1", errors)
        self.assertIn("inline event handlers present: 1", errors)

    def test_duplicate_document_policy_is_rejected(self) -> None:
        policy = MODULE.EXPECTED_CSP_POLICY_TEMPLATE.format(nonce=NONCE)
        headers = httpx.Headers(
            [
                ("Content-Security-Policy", policy),
                ("Content-Security-Policy", policy),
                ("Reporting-Endpoints", MODULE.EXPECTED_REPORTING_ENDPOINTS),
            ]
        )

        self.assertIn(
            "duplicate Content-Security-Policy",
            MODULE.document_csp_header_errors(headers, document_html(), "enforce"),
        )

    def test_non_document_responses_reject_csp_and_reporting_headers(self) -> None:
        headers = document_headers("enforce")

        errors = MODULE.non_document_csp_header_errors(headers)

        self.assertIn(
            "unexpected Content-Security-Policy on non-document response", errors
        )
        self.assertIn("unexpected Reporting-Endpoints on non-document response", errors)

    def test_live_smoke_covers_the_next_apple_icon_as_a_non_document(self) -> None:
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn('"edge_security_apple_icon_cache_busted"', source)
        self.assertIn('f"{args.edge_origin}/apple-icon.png"', source)

    def test_edge_owned_hsts_is_ignored_without_weakening_origin_policy(self) -> None:
        headers = dict(MODULE.EXPECTED_COMMON_SECURITY_HEADERS)
        headers["Strict-Transport-Security"] = "max-age=15552000"

        self.assertEqual(MODULE.common_security_header_errors(headers), [])

    def test_security_header_http_check_requires_expected_status(self) -> None:
        async def run_check() -> dict[str, object]:
            def handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    404,
                    headers=MODULE.EXPECTED_COMMON_SECURITY_HEADERS,
                    request=request,
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                return await MODULE.check_http_security_headers(
                    client,
                    "security_404",
                    "https://old-sparky.com/api/v1/missing",
                    expected_status=404,
                )

        result = MODULE.asyncio.run(run_check())

        self.assertTrue(result["ok"])

    def test_document_http_check_validates_header_and_html_nonce(self) -> None:
        async def run_check() -> dict[str, object]:
            def handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    headers=document_headers("enforce"),
                    text=document_html(),
                    request=request,
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                return await MODULE.check_http_document(
                    client,
                    "document",
                    "https://old-sparky.com/",
                    expected_status=200,
                    expected_csp_mode="enforce",
                    contains="Old Sparky Arena",
                    require_common_security_headers=True,
                )

        self.assertTrue(MODULE.asyncio.run(run_check())["ok"])

    def test_nonce_rotation_requires_distinct_values(self) -> None:
        nonces = [NONCE, "ZmVkY2JhOTg3NjU0MzIxMA=="]

        async def run_check() -> dict[str, object]:
            calls = 0

            def handler(request: httpx.Request) -> httpx.Response:
                nonlocal calls
                nonce = nonces[calls]
                calls += 1
                return httpx.Response(
                    200,
                    headers=document_headers("enforce", nonce),
                    text=document_html(nonce),
                    request=request,
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                return await MODULE.check_csp_nonce_rotation(
                    client,
                    "rotation",
                    "https://old-sparky.com/",
                    expected_csp_mode="enforce",
                )

        self.assertTrue(MODULE.asyncio.run(run_check())["ok"])

    def test_report_endpoint_posts_a_bounded_harmless_legacy_report(self) -> None:
        seen: dict[str, object] = {}

        async def run_check() -> dict[str, object]:
            def handler(request: httpx.Request) -> httpx.Response:
                seen["content_type"] = request.headers["Content-Type"]
                seen["payload"] = json.loads(request.content)
                return httpx.Response(204, request=request)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                return await MODULE.check_csp_report_endpoint(
                    client,
                    "report",
                    "https://old-sparky.com",
                    expected_csp_mode="enforce",
                )

        self.assertTrue(MODULE.asyncio.run(run_check())["ok"])
        self.assertEqual(seen["content_type"], "application/csp-report")
        payload = seen["payload"]
        assert isinstance(payload, dict)
        self.assertEqual(payload["csp-report"]["disposition"], "enforce")
        self.assertNotIn("script-sample", payload["csp-report"])


if __name__ == "__main__":
    unittest.main()
