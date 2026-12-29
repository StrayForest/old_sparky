from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tools" / "platform_install_nginx.py"
SPEC = importlib.util.spec_from_file_location("platform_install_nginx", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class PlatformInstallNginxTests(unittest.TestCase):
    def test_openssl_checks_are_bounded_and_systemctl_path_is_absolute(self) -> None:
        self.assertEqual(MODULE.SYSTEMCTL_BIN, "/usr/bin/systemctl")
        self.assertEqual(MODULE.OPENSSL_TIMEOUT_SECONDS, 30.0)

        def timed_out(command: list[str], **kwargs: object) -> None:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with mock.patch.object(MODULE.subprocess, "run", side_effect=timed_out):
            with self.assertRaisesRegex(RuntimeError, "timed out safely"):
                MODULE.run_captured(["openssl", "version"])

    def _validate_vhost_text(self, vhost_text: str) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            candidate = Path(temporary_dir) / "candidate.conf"
            candidate.write_text(vhost_text, encoding="utf-8")
            MODULE.validate_security_header_contract(
                candidate,
                MODULE.DEFAULT_SNIPPET_SOURCE,
                MODULE.DEFAULT_SNIPPET_DESTINATION,
            )

    def test_disabled_default_backup_is_outside_sites_enabled(self) -> None:
        self.assertNotEqual(
            MODULE.DEFAULT_OLD_DISABLED.parent,
            MODULE.DEFAULT_OLD_ENABLED.parent,
        )

    def test_cloudflare_file_accepts_only_cidr_directives(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            path = Path(temporary_dir) / "cloudflare.conf"
            path.write_text(
                "\n".join(
                    [f"set_real_ip_from 192.0.2.{index}/32;" for index in range(20)]
                ),
                encoding="ascii",
            )
            self.assertEqual(MODULE.validate_cloudflare_ranges(path), 20)
            path.write_text("include /tmp/untrusted.conf;\n", encoding="ascii")
            with self.assertRaises(ValueError):
                MODULE.validate_cloudflare_ranges(path)

    def test_default_vhost_and_snippet_match_approved_security_contract(self) -> None:
        MODULE.validate_security_header_contract(
            MODULE.DEFAULT_SOURCE,
            MODULE.DEFAULT_SNIPPET_SOURCE,
            MODULE.DEFAULT_SNIPPET_DESTINATION,
        )
        source_text = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")
        readiness_source = (
            "    location = /api/v1/health/ready {\n"
            "        satisfy any;"
        )
        self.assertEqual(source_text.count(readiness_source), 1)
        with tempfile.TemporaryDirectory() as temporary_dir:
            candidate = Path(temporary_dir) / "gha-1-2-abcdef123456"
            candidate.mkdir()
            rendered_text = MODULE.render_candidate_vhost(
                source_text.encode("utf-8"), candidate
            ).decode("utf-8")
            self.assertEqual(
                rendered_text.count(
                    "    location = /api/v1/health/ready {\n"
                    "        satisfy all;"
                ),
                1,
            )
            rendered_servers = MODULE._extract_exact_blocks(rendered_text, "server")
            public_tls_servers = [
                block
                for block in rendered_servers
                if "listen 443 ssl http2 default_server;" in block
            ]
            self.assertEqual(len(public_tls_servers), 1)
            public_tls_server = public_tls_servers[0]
            self.assertIn(MODULE.PUBLIC_GATE_INCLUDE, public_tls_server)
            media_locations = [
                line.removesuffix(" {")
                for line in public_tls_server
                if line.startswith("location ~ ") and "profiles/me/" in line
            ]
            self.assertEqual(len(media_locations), 1)
            media_pattern = re.compile(media_locations[0].removeprefix("location ~ "))
            for path in ("avatar", "team-avatar", "banner"):
                self.assertRegex(f"/api/v1/profiles/me/{path}", media_pattern)
            self.assertNotRegex("/api/v1/profiles/me/team-avatar/other", media_pattern)
            self.assertNotRegex("/api/v1/profiles/me/captain", media_pattern)
            media_blocks = MODULE._extract_exact_blocks("\n".join(public_tls_server), media_locations[0])
            self.assertEqual(len(media_blocks), 1)
            for directive in (
                "client_max_body_size 6m;",
                "limit_req zone=platform_media_uploads burst=10 nodelay;",
                "limit_conn platform_media_connections 2;",
                "proxy_request_buffering on;",
                "proxy_pass http://platform_api;",
            ):
                self.assertIn(directive, media_blocks[0])
            report_blocks = MODULE._extract_exact_blocks(
                "\n".join(public_tls_server),
                "location = /api/v1/security/csp-report",
            )
            self.assertEqual(len(report_blocks), 1)
            report_block = report_blocks[0]
            self.assertEqual(
                report_block[:3],
                (
                    "client_max_body_size 32k;",
                    "limit_req zone=platform_csp_reports burst=30 nodelay;",
                    "limit_req_status 429;",
                ),
            )
            self.assertIn("proxy_pass http://platform_api;", report_block)
            missing_readiness = source_text.replace(
                readiness_source,
                readiness_source.replace("satisfy any;", "satisfy all;"),
                1,
            )
            with self.assertRaises(ValueError):
                MODULE.render_candidate_vhost(
                    missing_readiness.encode("utf-8"),
                    candidate,
                )
            duplicate_readiness = source_text.replace(
                readiness_source,
                readiness_source + "\n" + readiness_source,
                1,
            )
            with self.assertRaises(ValueError):
                MODULE.render_candidate_vhost(
                    duplicate_readiness.encode("utf-8"),
                    candidate,
                )
            whitespace_duplicate = source_text.replace(
                "    location = /api/v1/health/ready {",
                "    location  =  /api/v1/health/ready {\n"
                "    location = /api/v1/health/ready {",
                1,
            )
            with self.assertRaises(ValueError):
                MODULE.render_candidate_vhost(
                    whitespace_duplicate.encode("utf-8"),
                    candidate,
                )
            for injected in (
                "        return 200;",
                "        rewrite ^ /? last;",
                "        if ($request_method = GET) {\n            return 200;\n        }",
            ):
                with self.subTest(directive=injected):
                    altered = source_text.replace(
                        readiness_source,
                        readiness_source + "\n" + injected,
                        1,
                    )
                    self.assertNotEqual(altered, source_text)
                    self.assertIn(readiness_source + "\n" + injected, altered)
                    with self.assertRaisesRegex(ValueError, "reviewed directive set"):
                        MODULE.render_candidate_vhost(altered.encode("utf-8"), candidate)
        snippet_text = MODULE.DEFAULT_SNIPPET_SOURCE.read_text(encoding="utf-8")
        self.assertNotIn("Content-Security-Policy", snippet_text)

    def test_web_upstream_uses_keepalive_without_websocket_headers(self) -> None:
        vhost = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")

        for upstream, port in (("platform_api", 8010), ("platform_web", 3000)):
            with self.subTest(upstream=upstream):
                (pool,) = MODULE._extract_exact_blocks(vhost, f"upstream {upstream}")
                self.assertIn(f"server 127.0.0.1:{port};", pool)
                self.assertIn("keepalive 32;", pool)
                self.assertIn("keepalive_timeout 3s;", pool)
                self.assertIn("keepalive_requests 64;", pool)

        for location in re.findall(r"^    (location .+) \{$", vhost, re.MULTILINE):
            (block,) = MODULE._extract_exact_blocks(vhost, location)
            if not any(line.startswith("proxy_pass ") for line in block):
                continue
            with self.subTest(location=location):
                if location == "location = /api/v1/health/ready":
                    self.assertEqual(block, MODULE.READINESS_SOURCE_DIRECTIVES)
                    continue
                self.assertIn("proxy_http_version 1.1;", block)
                self.assertEqual(
                    [line for line in block if line.startswith("proxy_set_header Connection ")],
                    ['proxy_set_header Connection "";'],
                )

        self.assertIn("proxy_pass http://platform_web;", vhost)
        self.assertNotIn("proxy_set_header Upgrade $http_upgrade;", vhost)
        self.assertNotIn("proxy_set_header Connection $platform_connection_upgrade;", vhost)

    def test_html_proxy_disables_response_buffering_and_exposes_transport_boundary(self) -> None:
        vhost = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")
        html_location = vhost[vhost.index("    location / {"):]

        self.assertIn("proxy_buffering off;", html_location)
        self.assertIn('add_header X-Accel-Buffering "no" always;', html_location)
        for field in (
            '"upstream_content_encoding":"$upstream_http_content_encoding"',
            '"content_encoding":"$sent_http_content_encoding"',
            '"upstream_transfer_encoding":"$upstream_http_transfer_encoding"',
            '"x_accel_buffering":"$sent_http_x_accel_buffering"',
        ):
            self.assertIn(field, vhost)

        api_location = vhost[vhost.index("    location /api/ "):vhost.index("    location /_next/static/")]
        self.assertNotIn("proxy_buffering off;", api_location)

    def test_access_log_keeps_upstream_connect_and_header_timing(self) -> None:
        vhost = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")

        self.assertIn('"upstream_connect_time":"$upstream_connect_time"', vhost)
        self.assertIn('"upstream_header_time":"$upstream_header_time"', vhost)
        self.assertIn('"upstream_time":"$upstream_response_time"', vhost)

    def test_public_api_clears_internal_diagnostic_authority(self) -> None:
        vhost = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")
        diagnostic_headers = (
            "X-Platform-SSR-Trace",
            "X-Platform-SSR-Request-Id",
            "X-Platform-SSR-CF-Ray",
            "X-Platform-SSR-Proxy-Start-Ms",
            "X-Platform-SSR-Request-Start-Ms",
            "X-Platform-Timeout-Diagnostic-ID",
        )
        api_locations = []
        for match in re.finditer(r"proxy_pass http://platform_api;", vhost):
            location_start = vhost.rfind("\n    location ", 0, match.start())
            opening_brace = vhost.index("{", location_start)
            depth = 0
            location_end = opening_brace
            for location_end in range(opening_brace, len(vhost)):
                if vhost[location_end] == "{":
                    depth += 1
                elif vhost[location_end] == "}":
                    depth -= 1
                    if depth == 0:
                        break
            api_locations.append(vhost[location_start:location_end + 1])

        self.assertGreater(len(api_locations), 0)
        for index, api_location in enumerate(api_locations):
            with self.subTest(location=index):
                self.assertIn("proxy_set_header X-Request-ID $request_id;", api_location)
                for header in diagnostic_headers:
                    self.assertIn(f'proxy_set_header {header} "";', api_location)

        self.assertIn("proxy_set_header CF-Ray $http_cf_ray;", api_locations[-1])

        (home,) = MODULE._extract_exact_blocks(vhost, "location = /api/v1/content/home")
        (generic,) = MODULE._extract_exact_blocks(vhost, "location /api/")
        self.assertEqual(
            [line for line in home if "Cache-Control" not in line],
            [line for line in generic if "Cache-Control" not in line],
        )

        self.assertIn(
            '"~^tdiag-[0-9]{1,32}-[0-9]{5}$" $http_x_platform_timeout_diagnostic_id;',
            vhost,
        )
        self.assertIn('"timeout_diagnostic_id":"$platform_timeout_diagnostic_id"', vhost)
        self.assertNotIn(
            '"timeout_diagnostic_id":"$http_x_platform_timeout_diagnostic_id"',
            vhost,
        )

    def test_main_config_is_valid(self) -> None:
        MODULE.validate_main_config(MODULE.DEFAULT_MAIN_SOURCE)

    def test_vhost_rejects_nginx_owned_csp_in_both_modes(self) -> None:
        original = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")
        include_line = f"    include {MODULE.DEFAULT_SNIPPET_DESTINATION};"
        for header_name in (
            "Content-Security-Policy",
            "Content-Security-Policy-Report-Only",
        ):
            with self.subTest(header_name=header_name):
                candidate = original.replace(
                    include_line,
                    f'{include_line}\n    add_header {header_name} "default-src \'none\'" always;',
                    1,
                )
                with self.assertRaisesRegex(ValueError, "must not own"):
                    self._validate_vhost_text(candidate)

    def test_csp_report_limit_contract_rejects_rate_burst_and_status_drift(self) -> None:
        original = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")
        replacements = (
            ("rate=60r/m", "rate=10r/m", "60 requests per minute"),
            ("client_max_body_size 32k", "client_max_body_size 64k", "32 KiB"),
            ("burst=30 nodelay", "burst=10 nodelay", "unexpected directive"),
            ("limit_req_status 429;", "limit_req_status 503;", "HTTP 429"),
        )
        for current, replacement, message in replacements:
            with self.subTest(replacement=replacement):
                with self.assertRaisesRegex(ValueError, message):
                    self._validate_vhost_text(original.replace(current, replacement, 1))

    def test_csp_report_location_preserves_correlation_headers(self) -> None:
        original = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")
        location_start = original.index("    location = /api/v1/security/csp-report {")
        location_end = original.index("\n    }", location_start)
        location = original[location_start:location_end]
        mutated_location = location.replace(
            "proxy_set_header CF-Ray $http_cf_ray;",
            "proxy_set_header CF-Ray missing;",
            1,
        )

        with self.assertRaisesRegex(ValueError, "correlation metadata"):
            self._validate_vhost_text(
                original[:location_start] + mutated_location + original[location_end:]
            )

    def test_non_csp_rate_limits_remain_unchanged(self) -> None:
        original = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "media rate policy"):
            self._validate_vhost_text(
                original.replace(
                    "zone=platform_media_uploads:1m rate=10r/m",
                    "zone=platform_media_uploads:1m rate=60r/m",
                    1,
                )
            )

    def test_cloudflare_real_ip_contract_rejects_drift(self) -> None:
        original = MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "real-IP policy"):
            self._validate_vhost_text(
                original.replace("real_ip_recursive on;", "real_ip_recursive off;", 1)
            )

    def test_local_add_header_requires_shared_security_snippet(self) -> None:
        include_line = (
            f"        include {MODULE.DEFAULT_SNIPPET_DESTINATION};\n"
        )
        with tempfile.TemporaryDirectory() as temporary_dir:
            candidate = Path(temporary_dir) / "candidate.conf"
            candidate.write_text(
                MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8").replace(
                    include_line,
                    "",
                    1,
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "local add_header"):
                MODULE.validate_security_header_contract(
                    candidate,
                    MODULE.DEFAULT_SNIPPET_SOURCE,
                    MODULE.DEFAULT_SNIPPET_DESTINATION,
                )

    def test_default_vhost_rejects_tls12_cipher_policy_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            candidate = Path(temporary_dir) / "candidate.conf"
            candidate.write_text(
                MODULE.DEFAULT_SOURCE.read_text(encoding="utf-8").replace(
                    "ECDHE-ECDSA-AES128-GCM-SHA256:",
                    "ECDHE-ECDSA-AES128-SHA:",
                    1,
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "TLS policy"):
                MODULE.validate_security_header_contract(
                    candidate,
                    MODULE.DEFAULT_SNIPPET_SOURCE,
                    MODULE.DEFAULT_SNIPPET_DESTINATION,
                )

    def test_install_rolls_back_vhost_and_snippet_together(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            source = root / "source.conf"
            snippet_source = root / "source-snippet.conf"
            available = root / "sites-available/deadlock-platform"
            enabled = root / "sites-enabled/deadlock-platform"
            snippet_destination = root / "snippets/security.conf"
            old_enabled = root / "sites-enabled/default"
            old_disabled = root / "sites-available/default.pre-domain"

            source.write_bytes(b"new vhost\n")
            snippet_source.write_bytes(b"new snippet\n")
            available.parent.mkdir(parents=True)
            enabled.parent.mkdir(parents=True)
            snippet_destination.parent.mkdir(parents=True)
            available.write_bytes(b"old vhost\n")
            available.chmod(0o640)
            snippet_destination.write_bytes(b"old snippet\n")
            snippet_destination.chmod(0o600)
            enabled.symlink_to(available)
            old_enabled.write_bytes(b"old default\n")

            with (
                mock.patch.object(MODULE.os, "geteuid", return_value=0),
                mock.patch.object(MODULE, "DEFAULT_OLD_ENABLED", old_enabled),
                mock.patch.object(MODULE, "DEFAULT_OLD_DISABLED", old_disabled),
                mock.patch.object(
                    MODULE,
                    "run_checked",
                    side_effect=RuntimeError("candidate invalid"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "candidate invalid"):
                    MODULE.install(
                        source,
                        available,
                        enabled,
                        "nginx",
                        False,
                        snippet_source=snippet_source,
                        snippet_destination=snippet_destination,
                    )

            self.assertEqual(available.read_bytes(), b"old vhost\n")
            self.assertEqual(stat.S_IMODE(available.stat().st_mode), 0o640)
            self.assertEqual(snippet_destination.read_bytes(), b"old snippet\n")
            self.assertEqual(stat.S_IMODE(snippet_destination.stat().st_mode), 0o600)
            self.assertTrue(enabled.is_symlink())
            self.assertEqual(enabled.readlink(), available)
            self.assertEqual(old_enabled.read_bytes(), b"old default\n")
            self.assertFalse(old_disabled.exists())

    def test_install_updates_pair_when_only_snippet_changed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            source = root / "source.conf"
            snippet_source = root / "source-snippet.conf"
            available = root / "sites-available/deadlock-platform"
            enabled = root / "sites-enabled/deadlock-platform"
            snippet_destination = root / "snippets/security.conf"
            old_enabled = root / "sites-enabled/default"
            old_disabled = root / "sites-available/default.pre-domain"

            source.write_bytes(b"same vhost\n")
            snippet_source.write_bytes(b"new snippet\n")
            available.parent.mkdir(parents=True)
            enabled.parent.mkdir(parents=True)
            snippet_destination.parent.mkdir(parents=True)
            available.write_bytes(source.read_bytes())
            available.chmod(0o644)
            snippet_destination.write_bytes(b"old snippet\n")
            snippet_destination.chmod(0o644)
            enabled.symlink_to(available)

            with (
                mock.patch.object(MODULE.os, "geteuid", return_value=0),
                mock.patch.object(MODULE, "DEFAULT_OLD_ENABLED", old_enabled),
                mock.patch.object(MODULE, "DEFAULT_OLD_DISABLED", old_disabled),
                mock.patch.object(MODULE, "run_checked") as run_checked,
            ):
                changed = MODULE.install(
                    source,
                    available,
                    enabled,
                    "nginx",
                    False,
                    snippet_source=snippet_source,
                    snippet_destination=snippet_destination,
                )

            self.assertTrue(changed)
            self.assertEqual(available.read_bytes(), source.read_bytes())
            self.assertEqual(snippet_destination.read_bytes(), snippet_source.read_bytes())
            self.assertEqual(enabled.readlink(), available)
            run_checked.assert_called_once_with(
                ["nginx", "-t"], timeout=MODULE.NGINX_CONFIG_TIMEOUT_SECONDS
            )

if __name__ == "__main__":
    unittest.main()
