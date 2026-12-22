from contextlib import redirect_stdout
import gzip
from io import BytesIO, StringIO
import json
import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools import platform_origin_traffic as traffic
from tools.platform_production_qa import (
    collect_nginx_access_records,
    parse_request_perf_line,
    parse_request_perf_start_line,
    parse_ssr_event_loop_line,
    parse_ssr_perf_line,
    parse_ssr_stream_line,
    parse_ssr_workspace_error_line,
    summarize_request_perf_logs,
    summarize_ssr_observability,
)


class SsrObservabilityTests(unittest.TestCase):
    def _assert_workspace_error_tuple_is_closed_and_summary_joins_unique_ids_only(self) -> None:
        raw = (
            "web[1]: ssr_error request_id=req-private-1 cf_ray=ray-private-1 "
            "diagnostic_run_id=0123456789abcdef0123456789abcdef "
            "stage=tournament_workspace family=platform_api_error status=500 "
            "response_code=unavailable"
        )
        parsed = parse_ssr_workspace_error_line(raw)
        self.assertEqual(parsed["status"], 500)
        self.assertIsNone(
            parse_ssr_workspace_error_line(raw + " email=operator@example.test")
        )
        self.assertIsNone(
            parse_ssr_workspace_error_line(raw.replace("status=500", "status=500 status=503"))
        )
        self.assertIsNone(
            parse_ssr_workspace_error_line(raw.replace("status=500", "status=200"))
        )

        summary = summarize_ssr_observability(
            [raw],
            [
                {
                    "request_id": "req-private-1",
                    "method": "GET",
                    "uri": "/tournaments/private-slug",
                    "status": 500,
                    "upstream_status": "500",
                    "request_time": "2.4",
                    "upstream_time": "2.3",
                }
            ],
        )
        errors = summary["ssr_workspace_errors"]
        self.assertEqual(errors["population"], "sampled_ssr_requests")
        self.assertEqual(errors["matched_by_request_id"], 1)
        self.assertEqual(errors["by_status"], {"500": 1})
        self.assertEqual(errors["matched_nginx_statuses"], {"500": 1})
        self.assertEqual(errors["matched_upstream_statuses"], {"500": 1})
        serialized = json.dumps(summary)
        for secret in ("req-private-1", "ray-private-1", "0123456789abcdef"):
            self.assertNotIn(secret, serialized)

        duplicate = summarize_ssr_observability(
            [raw, raw],
            [
                {
                    "request_id": "req-private-1",
                    "method": "GET",
                    "uri": "/tournaments/private-slug",
                    "status": 500,
                }
            ],
        )["ssr_workspace_errors"]
        self.assertEqual(duplicate["ambiguous_request_ids"], 2)
        self.assertEqual(duplicate["matched_by_request_id"], 0)

    def test_ssr_stage_parser_keeps_only_safe_scalar_diagnostics(self) -> None:
        self._assert_workspace_error_tuple_is_closed_and_summary_joins_unique_ids_only()
        self.assertIs(
            parse_request_perf_line(
                "api: request_perf status=503 authenticated_read_admission_shed=True"
            )["authenticated_read_admission_shed"],
            True,
        )
        self.assertIs(
            parse_request_perf_line(
                "api: request_perf status=200 authenticated_read_admission_shed=False"
            )["authenticated_read_admission_shed"],
            False,
        )
        self.assertIs(
            parse_request_perf_line(
                "api: request_perf status=503 authenticated_read_admission_shed=1"
            )["authenticated_read_admission_shed"],
            True,
        )
        self.assertIs(
            parse_request_perf_line(
                "api: request_perf status=200 authenticated_read_admission_shed=0"
            )["authenticated_read_admission_shed"],
            False,
        )
        malformed = parse_request_perf_line(
            "api: request_perf status=503 authenticated_read_admission_shed=maybe"
        )
        self.assertNotIn("authenticated_read_admission_shed", malformed)
        shed_summary = summarize_request_perf_logs(
            [
                "api: request_perf request_id=private-1 method=GET "
                "path=/api/v1/tournaments/demo/workspace "
                "status=503 authenticated_read_admission_shed=True",
                "api: request_perf request_id=private-2 method=GET "
                "path=/api/v1/tournaments/demo/workspace "
                "status=503 authenticated_read_admission_shed=False",
                "api: request_perf request_id=private-3 method=GET "
                "path=/api/v1/tournaments/demo/workspace "
                "status=503 authenticated_read_admission_shed=malformed",
            ],
            tournament_slug="demo",
        )
        self.assertEqual(
            shed_summary["authenticated_read_admission_shed"],
            {"observed": 2, "shed": 1, "not_shed": 1, "unknown": 1},
        )
        serialized_shed_summary = json.dumps(shed_summary)
        for private_value in ("private-1", "private-2", "private-3", "/api/v1/tournaments/"):
            self.assertNotIn(private_value, serialized_shed_summary)
        workspace_summary = shed_summary["by_route"].get("tournament_workspace")
        self.assertEqual(
            workspace_summary["authenticated_read_admission_shed"],
            {"observed": 2, "shed": 1, "not_shed": 1, "unknown": 1},
        )
        row = parse_ssr_perf_line(
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=tournament_workspace "
            "duration_ms=123.456 outcome=ok"
        )
        self.assertEqual(row["request_id"], "req-1")
        self.assertEqual(row["stage"], "tournament_workspace")
        self.assertEqual(row["duration_ms"], 123.456)
        self.assertIsNone(parse_ssr_perf_line("ssr_perf stage=missing-request duration_ms=1"))
        self.assertIsNone(
            parse_ssr_perf_line(
                "ssr_perf request_id=req-1 stage=bad duration_ms=NaN"
            )
        )
        self.assertEqual(
            parse_ssr_event_loop_line(
                "ssr_event_loop p50_ms=1.000 p95_ms=4.000 p99_ms=6.000 max_ms=8.000 "
                "mean_ms=2.000 elu=0.910000 cpu_pct=87.500 gc_count=2 gc_duration_ms=3.250"
            )["p95_ms"],
            4.0,
        )
        self.assertIsNone(
            parse_ssr_event_loop_line(
                "ssr_event_loop p50_ms=1.000 p95_ms=NaN"
            )
        )
        event_loop = parse_ssr_event_loop_line(
            "ssr_event_loop p50_ms=1.000 p95_ms=4.000 p99_ms=6.000 max_ms=8.000 "
            "mean_ms=2.000 elu=0.910000 cpu_pct=87.500 gc_count=2 gc_duration_ms=3.250"
        )
        self.assertEqual(event_loop["p99_ms"], 6.0)
        self.assertEqual(event_loop["elu"], 0.91)
        self.assertEqual(event_loop["cpu_pct"], 87.5)
        self.assertEqual(event_loop["gc_count"], 2.0)
        stream = parse_ssr_stream_line(
            "ssr_stream request_id=req-1 cf_ray=ray-1 stage=first_body_write_attempt "
            "elapsed_ms=123 status=200 active_requests=7 writable_finished=0 write_count=1 "
            "body_bytes=42 response_error=0"
        )
        self.assertEqual(stream["elapsed_ms"], 123.0)
        self.assertEqual(stream["status"], 200)
        self.assertEqual(stream["active_requests"], 7)
        self.assertEqual(stream["writable_finished"], 0)
        self.assertEqual(stream["write_count"], 1)
        self.assertEqual(stream["body_bytes"], 42)
        self.assertIsNone(parse_ssr_stream_line("ssr_stream stage=missing-request elapsed_ms=1"))
        self.assertIsNone(
            parse_ssr_stream_line(
                "ssr_stream request_id=req-1 stage=bad elapsed_ms=Infinity"
            )
        )

        self.assertEqual(
            parse_request_perf_start_line(
                "2026-09-10T10:00:01.123456+00:00 api[1]: "
                "request_perf_start request_id=tdiag-123-00001 "
                "diagnostic_id=tdiag-123-00001 method=GET path=/api/v1/auth/bootstrap"
            )["diagnostic_id"],
            "tdiag-123-00001",
        )

    def test_ssr_summary_correlates_sampled_stages_without_serializing_ids_or_uris(self) -> None:
        web_lines = [
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=auth_bootstrap_fetch duration_ms=12.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=internal_read_admission_wait duration_ms=0.025 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=auth_http_fetch duration_ms=7.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=auth_body_parse duration_ms=0.250 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=auth_projection duration_ms=0.050 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=tournament_workspace duration_ms=80.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=workspace_http_fetch duration_ms=60.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=workspace_body_parse duration_ms=4.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=workspace_projection duration_ms=2.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=tournament_detail_data_ready duration_ms=90.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=page_component duration_ms=110.000 outcome=ok",
            "ssr_event_loop p50_ms=1.000 p95_ms=4.000 max_ms=8.000 mean_ms=2.000",
            "ssr_event_loop p50_ms=1.000 p95_ms=4.000 p99_ms=6.000 max_ms=8.000 "
            "mean_ms=2.000 elu=0.910000 cpu_pct=87.500 gc_count=2 gc_duration_ms=3.250",
        ]
        records = [
            {
                "time": "2026-09-03T10:00:01+00:00",
                "request_id": "req-1",
                "method": "GET",
                "uri": "/tournaments/private-fixture-slug",
                "status": 200,
                "request_time": "0.120",
                "upstream_connect_time": "0.002",
                "upstream_header_time": "0.050",
                "upstream_time": "0.110",
            },
        ]

        summary = summarize_ssr_observability(web_lines, records)
        serialized = json.dumps(summary)
        correlated = summary["correlated_html"]
        self.assertEqual(correlated["requests"], 1)
        self.assertEqual(summary["event_loop"]["p99_ms"]["p95_ms"], 6.0)
        self.assertEqual(summary["event_loop"]["elu"]["p95"], 0.91)
        self.assertEqual(summary["event_loop"]["cpu_pct"]["p95"], 87.5)
        self.assertEqual(summary["event_loop"]["gc_count"]["p95"], 2.0)
        self.assertEqual(correlated["upstream_time_ms"]["p50_ms"], 110.0)
        self.assertEqual(correlated["upstream_connect_time_ms"]["p50_ms"], 2.0)
        self.assertEqual(correlated["upstream_header_time_ms"]["p50_ms"], 50.0)
        self.assertEqual(
            correlated["stage_ms"]["tournament_workspace"]["p50_ms"],
            80.0,
        )
        self.assertEqual(
            correlated["stage_ms"]["internal_read_admission_wait"]["p50_ms"],
            0.025,
        )
        self.assertEqual(correlated["stage_ms"]["workspace_http_fetch"]["p50_ms"], 60.0)
        self.assertEqual(correlated["stage_ms"]["workspace_body_parse"]["p50_ms"], 4.0)
        self.assertEqual(correlated["stage_ms"]["workspace_projection"]["p50_ms"], 2.0)
        self.assertEqual(correlated["stage_ms"]["page_component"]["p50_ms"], 110.0)
        self.assertEqual(
            correlated["unattributed_upstream_after_data_ms"]["p50_ms"],
            20.0,
        )
        self.assertNotIn("private-fixture-slug", serialized)
        self.assertNotIn("req-1", serialized)

    def test_ssr_summary_includes_opt_in_memory_telemetry(self) -> None:
        summary = summarize_ssr_observability(
            [
                "ssr_event_loop pid=1234 p50_ms=1.000 p95_ms=4.000 p99_ms=6.000 "
                "max_ms=8.000 mean_ms=2.000 elu=0.910000 cpu_pct=87.500 "
                "gc_count=2 gc_duration_ms=3.250 rss_bytes=100000 "
                "heap_total_bytes=80000 heap_used_bytes=50000 "
                "external_bytes=25000 array_buffers_bytes=12000",
            ],
            [],
        )

        self.assertEqual(
            summary["event_loop"]["memory"]["rss_bytes"]["p95"],
            100000.0,
        )
        self.assertEqual(
            summary["event_loop"]["memory"]["array_buffers_bytes"]["p95"],
            12000.0,
        )
        self.assertEqual(
            summary["event_loop"]["by_pid"]["1234"]["memory"]["rss_bytes"]["p95"],
            100000.0,
        )

    def test_nginx_collection_filters_records_to_requested_window(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "platform-access.log"
            path.write_text(
                "{\"time\":\"2026-09-03T10:00:01+00:00\",\"status\":200}\n"
                "{\"time\":\"2026-09-03T10:00:10+00:00\",\"status\":200}\n",
                encoding="utf-8",
            )
            records = collect_nginx_access_records(
                datetime(2026, 9, 3, 10, 0, 0, tzinfo=UTC),
                datetime(2026, 9, 3, 10, 0, 5, tzinfo=UTC),
                log_path=path,
            )
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["status"], 200)

        with self.subTest("whole-site windows include rotations and exclude setup and cleanup"):
            self._check_origin_windows()
        with self.subTest("interface deltas require an unbroken matched UTC timeline"):
            self._check_interface_windows()

    def _check_origin_windows(self):
        prefix = "2026-01-01T00:00:"
        stamps = [prefix + value + "Z" for value in ("10", "12.4", "18.3", "20.1")]
        base = traffic.utc(prefix + "00Z")
        bounds = traffic.windows(*stamps, now=base + 31)
        self.assertEqual(
            [(start - base, end - base) for start, end in bounds.values()],
            [(6, 9), (14, 17), (22, 25)],
        )
        for invalid in (stamps[::-1], [*stamps[:2], stamps[1], stamps[3]], [*stamps[:3], "private"]):
            with self.assertRaises(traffic.Unavailable):
                traffic.windows(*invalid, now=base + 31)
        with self.assertRaisesRegex(traffic.Unavailable, "await_log_flush"):
            traffic.windows(*stamps, now=base + 30)

        def line(second, status=200, host="old-sparky.com"):
            return (json.dumps({
                "time": f"2026-01-01T02:00:{second:02d}+02:00", "host": host,
                "status": status, "bytes": 100, "request_time": second / 1000,
                "remote_addr": "private-address", "uri": "/private-path", "request_id": "private-id",
            }) + "\n").encode()

        with (
            TemporaryDirectory() as root,
            patch.object(traffic, "LOG_DIR", Path(root)),
            patch.object(traffic, "_owners", return_value={os.geteuid()}),
        ):
            active = Path(root) / traffic.LOG_NAME
            old = active.with_suffix(".log.1.gz")
            old.write_bytes(gzip.compress(line(5) + line(6) + line(8, 429) + line(9)))
            active.write_bytes(
                line(16, 503) + line(14, 499) + line(15, host="private.invalid")
                + line(17) + line(21) + line(25)
            )
            result = traffic.site_traffic(bounds)
            self.assertEqual(result["before"]["429"], 1)
            self.assertEqual(result["before"]["requests"], 2)
            self.assertEqual(result["during"], {
                "requests": 2, "body_bytes": 200, "4xx": 1, "5xx": 1, "429": 0, "499": 1,
                "requests_per_second": 0.667, "body_bytes_per_second": 66.667,
                "request_ms": {"p50": 14.0, "p95": 16.0, "p99": 16.0},
            })
            self.assertEqual(result["after"]["requests"], 0)
            self.assertIsNone(result["after"]["request_ms"]["p95"])
            self.assertNotIn("private", json.dumps(result))
            # A URI may contain raw non-UTF-8 octets. Neither valid nor invalid
            # opaque strings enter the measured projection.
            damaged = active.read_bytes().replace(b"private-path", b"private-\xffpath")
            active.write_bytes(damaged)
            old.write_bytes(gzip.compress(gzip.decompress(old.read_bytes()).replace(b"private-id", b"private-\xc3(")))
            self.assertEqual(traffic.site_traffic(bounds), result)
            self.assertEqual(set(traffic._decode_access_row(damaged.splitlines()[0])), traffic.MEASURED)
            duplicate = old.with_suffix("")
            duplicate.write_bytes(line(5))
            with self.assertRaisesRegex(traffic.Unavailable, "rotation_ambiguous"):
                traffic.site_traffic(bounds)
            duplicate.unlink()
            compressed = old.read_bytes()
            old.write_bytes(compressed[:-4])
            with self.assertRaises(EOFError):
                traffic.site_traffic(bounds)
            old.write_bytes(gzip.compress(line(6)))
            with self.assertRaisesRegex(traffic.Unavailable, "log_coverage"):
                traffic.site_traffic(bounds)
            old.write_bytes(compressed)
            with patch.object(traffic, "MAX_BYTES", active.stat().st_size), self.assertRaisesRegex(
                traffic.Unavailable, "log_size"
            ):
                traffic.site_traffic(bounds)
            active.chmod(0o666)
            with self.assertRaisesRegex(traffic.Unavailable, "unsafe_log"):
                traffic.site_traffic(bounds)
            active.chmod(0o600)
            self.assertEqual(traffic._Snapshot(BytesIO(b"logextra"), 3, float("inf")).read(), b"log")
            with self.assertRaisesRegex(traffic.Unavailable, "log_budget"):
                traffic._Snapshot(BytesIO(b""), 0, -1).read()
            raw = line(26)
            for bad in (
                b"private\n", line(26, True), line(26)[:-1], b"x" * (traffic.MAX_LINE + 1),
                raw.replace(b'"uri"', b'"ur\xffi"'), raw.replace(b'"uri"', b'"unexpected"'),
                raw.replace(b"private", b"\\udcff"), raw.replace(b'"host"', b'"host":"first","host"'),
                raw.replace(b"old-sparky", b"old-\xffsparky"), raw.replace(b"T02:", b"\xff02:"),
                raw.replace(b"200", b"2\xff0"), raw.replace(b"100", b"1\xff0"),
                raw.replace(b"0.026", b"0.0\xff6"), raw.replace(b"0.026", b"NaN"),
                raw.replace(b'"private-id"', b'{"value":"private"}'), line(26, 900, "other.invalid"),
                raw.replace(b'"request_id": "private-id"', b'"connection": true'),
            ):
                active.write_bytes(line(25) + bad)
                out = StringIO()
                with redirect_stdout(out), patch.object(traffic.time, "time", return_value=base + 31):
                    code = traffic.main([
                        "compare", "--setup-start", stamps[0], "--phase-start", stamps[1],
                        "--phase-end", stamps[2], "--cleanup-end", stamps[3],
                    ])
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out.getvalue())["status"], "unavailable")
                self.assertNotIn("private", out.getvalue())
            active.write_bytes(line(24))
            with self.assertRaisesRegex(traffic.Unavailable, "log_coverage"):
                traffic.site_traffic(bounds)
            with patch.object(traffic, "MAX_ROWS", 2), self.assertRaisesRegex(traffic.Unavailable, "log_budget"):
                traffic.site_traffic(bounds)
            old.unlink()
            old.symlink_to(active)
            with self.assertRaisesRegex(traffic.Unavailable, "unsafe_log"):
                traffic.site_traffic(bounds)

    def _check_interface_windows(self):
        route = "private0 00000000 00000000 0003 0 0 0 00000000 0 0 0"
        dev = "private0: 10 0 1 2 0 0 0 0 20 0 3 4 0 0 0 0"
        with (
            patch.object(traffic, "_proc_lines", side_effect=[["header", route], ["h", "h", dev]]),
            patch.object(traffic.socket, "if_nametoindex", return_value=7),
        ):
            self.assertEqual(traffic._snapshot(), (("private0", 7), [10, 20, 2, 4, 1, 3]))
        with (
            patch.object(traffic, "_proc_lines", return_value=["header", route, route]),
            self.assertRaisesRegex(traffic.Unavailable, "ambiguous_default_route"),
        ):
            traffic._snapshot()

        def sample(values):
            with patch.object(traffic, "time") as clock, patch.object(traffic, "_snapshot", side_effect=values):
                ticks = [i * traffic.NS for i in range(len(values) + 1)]
                clock.time_ns.side_effect = ticks
                clock.monotonic_ns.side_effect = [ticks[0], *(t for t in ticks[1:] for _ in range(2))]
                return traffic.capture(len(values) - 1)

        readings = [("private0", [i * n for n in range(1, 7)]) for i in range(7)]
        raw = sample(readings)
        bounds = {"before": (1, 3), "during": (3, 5), "after": (5, 7)}
        result = traffic.interface_traffic(bounds, json.dumps(raw).encode())
        self.assertNotIn("private", json.dumps([raw, result]))
        for row in result.values():
            self.assertEqual(row["rx_bytes_per_second"], 1)
            self.assertEqual(row["tx_bytes_per_second"], 2)
            self.assertEqual(row["intervals"], 2)
            self.assertEqual(row["tx_errors"], 12)
        for invalid in (readings[::-1], [readings[0], ("private1", readings[1][1])]):
            with self.assertRaises(traffic.Unavailable):
                sample(invalid)
        rows = raw["intervals"]
        for bad in (rows[1:], rows[:-1], rows[:1] + rows[2:], [*rows, rows[-1]]):
            with self.assertRaises(traffic.Unavailable):
                traffic.interface_traffic(bounds, json.dumps({"schema": 1, "intervals": bad}).encode())
        rows[0][2] //= 2
        with self.assertRaisesRegex(traffic.Unavailable, "sample_clock"):
            traffic.interface_traffic(bounds, json.dumps(raw).encode())

    def test_ssr_summary_ignores_malformed_status(self) -> None:
        records = [
            {
                "time": "2026-09-03T10:00:01+00:00",
                "method": "GET",
                "uri": "/tournaments/fixture",
                "status": "not-a-status",
            },
        ]
        summary = summarize_ssr_observability([], records)
        self.assertEqual(summary["nginx_html"]["requests"], 0)

    def test_ssr_summary_retains_correlated_timeline_and_api_metrics(self) -> None:
        web_lines = [
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=http_request_start "
            "start_ms=-12.000 end_ms=-12.000 duration_ms=0.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=proxy_start "
            "start_ms=-7.000 end_ms=-7.000 duration_ms=0.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=proxy_to_root_layout_start "
            "start_ms=-7.000 end_ms=0.000 duration_ms=7.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=request_to_proxy "
            "start_ms=-12.000 end_ms=-7.000 duration_ms=5.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=root_layout_start "
            "start_ms=0.000 end_ms=0.000 duration_ms=0.000 outcome=ok",
            "ssr_perf request_id=req-1 cf_ray=ray-1 stage=root_layout "
            "start_ms=0.000 end_ms=4.000 duration_ms=4.000 outcome=ok",
            "ssr_stream request_id=req-1 cf_ray=ray-1 stage=response_stream_start "
            "elapsed_ms=21 status=200 writable_finished=0 write_count=0 body_bytes=0 response_error=0",
            "ssr_stream request_id=req-1 cf_ray=ray-1 stage=first_body_write_attempt "
            "elapsed_ms=23 status=200 writable_finished=0 write_count=1 body_bytes=42 response_error=0",
            "ssr_stream request_id=req-1 cf_ray=ray-1 stage=response_finish "
            "elapsed_ms=25 status=200 writable_finished=1 write_count=2 body_bytes=48 response_error=0",
            "ssr_stream request_id=req-1 cf_ray=ray-1 stage=response_close "
            "elapsed_ms=25 status=200 writable_finished=1 write_count=2 body_bytes=48 response_error=0",
        ]
        api_lines = [
            "request_perf request_id=req-1 method=GET path=/api/v1/auth/bootstrap "
            "route=/api/v1/auth/bootstrap status=200 total_ms=18.5 sql_ms=2.5 "
            "sql_count=2 pool_checkout_wait_ms=1.5 pool_connection_hold_ms=3.5 "
            "compute_ms=4.5 response_bytes=120",
        ]
        summary = summarize_ssr_observability(
            web_lines,
            [
                {
                    "request_id": "req-1",
                    "method": "GET",
                    "uri": "/tournaments/fixture",
                    "status": 200,
                    "request_time": "0.050",
                    "upstream_header_time": "0.040",
                    "upstream_time": "0.045",
                }
            ],
            api_lines,
        )

        correlated = summary["correlated_html"]
        self.assertEqual(correlated["requests"], 1)
        self.assertEqual(correlated["stream_stage_presence"]["first_body_write_attempt"], 1)
        self.assertTrue(correlated["timeline"][0]["stream_clock_aligned"])
        timeline = correlated["timeline"][0]["timeline"]
        self.assertEqual(
            [event["stage"] for event in timeline],
            [
                "http_request_start",
                "request_to_proxy",
                "proxy_start",
                "proxy_to_root_layout_start",
                "root_layout_start",
                "root_layout",
                "response_stream_start",
                "first_body_write_attempt",
                "response_finish",
                "response_close",
            ],
        )
        self.assertEqual(timeline[7]["start_ms"], 11.0)
        self.assertEqual(summary["ssr_stream"]["integrity"]["response_finish_requests"], 1)
        self.assertEqual(summary["ssr_stream"]["integrity"]["close_without_finish_requests"], 0)
        self.assertEqual(summary["ssr_stream"]["integrity"]["body_bytes"]["p50_ms"], 48.0)
        self.assertEqual(
            correlated["timeline"][0]["api_request_perf"][0]["route_class"],
            "auth_bootstrap",
        )
        serialized = json.dumps(summary)
        self.assertNotIn("req-1", serialized)

    def test_ssr_summary_falls_back_to_cf_ray_for_direct_api_hop(self) -> None:
        summary = summarize_ssr_observability(
            [
                "ssr_perf request_id=req-1 cf_ray=ray-1 stage=http_request_start "
                "start_ms=-10.000 end_ms=-10.000 duration_ms=0.000 outcome=ok",
            ],
            [
                {
                    "request_id": "req-1",
                    "cf_ray": "ray-1",
                    "method": "GET",
                    "uri": "/tournaments/fixture",
                    "status": 200,
                    "request_time": "0.050",
                    "upstream_header_time": "0.040",
                    "upstream_time": "0.045",
                }
            ],
            [
                "request_perf request_id=api-generated method=GET "
                "path=/api/v1/auth/bootstrap route=/api/v1/auth/bootstrap "
                "status=200 cf_ray=ray-1 total_ms=18.5 sql_ms=2.5",
            ],
        )

        correlated = summary["correlated_html"]
        self.assertEqual(correlated["api_request_perf_join"]["api_rows"], 1)
        self.assertEqual(correlated["api_request_perf_join"]["matched_by_request_id"], 0)
        self.assertEqual(correlated["api_request_perf_join"]["matched_by_cf_ray"], 1)
        self.assertEqual(
            correlated["timeline"][0]["api_request_perf_correlation"],
            "cf_ray",
        )
        self.assertEqual(
            correlated["timeline"][0]["api_request_perf"][0]["route_class"],
            "auth_bootstrap",
        )

    def test_ssr_summary_keeps_nginx_request_id_canonical_with_diagnostic_metadata(self) -> None:
        diagnostic_id = "tdiag-123-00001"
        summary = summarize_ssr_observability(
            [
                "ssr_perf request_id=nginx-owned-id cf_ray=ray-1 "
                "stage=root_layout duration_ms=4.000 outcome=ok",
            ],
            [
                {
                    "request_id": "nginx-owned-id",
                    "timeout_diagnostic_id": diagnostic_id,
                    "cf_ray": "ray-1",
                    "method": "GET",
                    "uri": "/tournaments/fixture",
                    "status": 200,
                    "request_time": "0.050",
                    "upstream_header_time": "0.040",
                    "upstream_time": "0.045",
                }
            ],
            [
                "request_perf request_id=nginx-owned-id method=GET "
                "path=/api/v1/auth/bootstrap route=/api/v1/auth/bootstrap "
                "status=200 total_ms=18.5 sql_ms=2.5",
            ],
        )

        correlated = summary["correlated_html"]
        self.assertEqual(correlated["requests"], 1)
        self.assertEqual(correlated["api_request_perf_join"]["matched_by_diagnostic_id"], 0)
        self.assertEqual(correlated["api_request_perf_join"]["matched_by_request_id"], 1)
        self.assertNotIn("diagnostic_id", correlated["timeline"][0])
        self.assertEqual(correlated["timeline"][0]["api_request_perf_correlation"], "request_id")
        self.assertNotIn(diagnostic_id, json.dumps(summary))

    def test_ssr_summary_marks_close_without_finish_as_response_integrity_failure(self) -> None:
        summary = summarize_ssr_observability(
            [
                "ssr_perf request_id=req-2 cf_ray=ray-2 stage=http_request_start "
                "start_ms=-10.000 end_ms=-10.000 duration_ms=0.000 outcome=ok",
                "ssr_stream request_id=req-2 cf_ray=ray-2 stage=response_close "
                "elapsed_ms=10 status=200 writable_finished=0 write_count=1 "
                "body_bytes=4 response_error=1",
            ],
            [
                {
                    "request_id": "req-2",
                    "method": "GET",
                    "uri": "/tournaments/fixture",
                    "status": 200,
                    "request_time": "0.020",
                    "upstream_header_time": "0.010",
                    "upstream_time": "0.015",
                }
            ],
        )

        integrity = summary["ssr_stream"]["integrity"]
        self.assertEqual(integrity["response_error_requests"], 1)
        self.assertEqual(integrity["close_without_finish_requests"], 1)
        self.assertEqual(summary["correlated_html"]["timeline"][0]["timeline"][1]["writable_finished"], 0)

    def test_timeout_summary_joins_diagnostic_id_to_next_ssr_api_and_event_loop(self) -> None:
        diagnostic_id = "tdiag-123-00001"
        summary = summarize_ssr_observability(
            [
                f"2026-09-10T10:00:01.200000+00:00 web[1]: ssr_perf request_id={diagnostic_id} "
                "cf_ray=ray-1 stage=root_layout_start start_ms=0.000 end_ms=0.000 "
                "duration_ms=0.000 outcome=ok",
                f"2026-09-10T10:00:01.300000+00:00 web[1]: ssr_stream request_id={diagnostic_id} "
                "cf_ray=ray-1 stage=request_start elapsed_ms=2 status=200 active_requests=7 "
                "writable_finished=0 write_count=0 body_bytes=0 response_error=0",
                "2026-09-10T10:00:01.400000+00:00 web[1]: ssr_event_loop p50_ms=1.000 "
                "p95_ms=18.000 p99_ms=25.000 max_ms=30.000 mean_ms=2.000 "
                "elu=0.920000 cpu_pct=91.000 gc_count=1 gc_duration_ms=2.000",
            ],
            [
                {
                    "time": "2026-09-10T10:00:31+00:00",
                    "request_id": "nginx-1",
                    "timeout_diagnostic_id": diagnostic_id,
                    "cf_ray": "ray-1",
                    "method": "GET",
                    "uri": "/tournaments/fixture",
                    "status": 200,
                    "request_completion": "OK",
                    "request_time": "30.100",
                    "upstream_connect_time": "0.002",
                    "upstream_header_time": "30.000",
                    "upstream_time": "30.050",
                    "upstream_status": "200",
                    "upstream_addr": "127.0.0.1:3000",
                }
            ],
            [
                "2026-09-10T10:00:01.250000+00:00 api[1]: request_perf_start "
                f"request_id={diagnostic_id} diagnostic_id={diagnostic_id} method=GET "
                "path=/api/v1/auth/bootstrap",
                "2026-09-10T10:00:01.500000+00:00 api[1]: request_perf "
                f"request_id={diagnostic_id} diagnostic_id={diagnostic_id} method=GET "
                "path=/api/v1/auth/bootstrap route=/api/v1/auth/bootstrap status=200 "
                "total_ms=18.5 sql_ms=2.5 sql_count=2 pool_checkout_wait_ms=1.5 "
                "pool_connection_hold_ms=3.5 compute_ms=4.5 response_bytes=120",
            ],
            timeout_diagnostic_ids={diagnostic_id},
        )

        timeout = summary["timeout_diagnostics"]
        self.assertEqual(timeout["requested_ids"], 1)
        self.assertEqual(timeout["nginx_records"], 1)
        row = timeout["rows"][0]
        self.assertTrue(row["next"]["accepted"])
        self.assertTrue(row["next"]["upstream_completed"])
        self.assertTrue(row["ssr"]["started_observed"])
        self.assertEqual(row["ssr"]["stream_events"][0]["active_requests"], 7)
        self.assertTrue(row["api"]["call_started_observed"])
        self.assertTrue(row["api"]["call_completed_observed"])
        self.assertEqual(summary["event_loop"]["samples_detail"][0]["cpu_pct"], 91.0)

    def test_nginx_numeric_request_time_is_reported(self) -> None:
        summary = summarize_ssr_observability(
            [],
            [
                {
                    "method": "GET",
                    "uri": "/tournaments/private-slug?invite_code=PRIVATE-TOKEN",
                    "status": 200,
                    "upstream_status": "200",
                    "request_time": 1.25,
                    "upstream_time": "1.10",
                },
                {
                    "method": "GET",
                    "uri": "/tournaments/another-private-slug",
                    "status": 500,
                    "upstream_status": "500",
                    "request_time": "0.500",
                    "upstream_connect_time": "0.003",
                    "upstream_header_time": "0.300",
                    "upstream_time": "0.450",
                },
                {
                    "method": "GET",
                    "uri": "/tournaments/third-private-slug",
                    "status": 503,
                    # Count each upstream attempt; the trailing "-" means
                    # an additional attempt has no reported response status.
                    "upstream_status": "502, 503 : -",
                    "request_time": "1.500",
                    "upstream_connect_time": "0.010",
                    "upstream_header_time": "1.000",
                    "upstream_time": "1.400",
                },
                {
                    "method": "POST",
                    "uri": "/tournaments/not-a-page",
                    "status": 500,
                    "upstream_status": "500",
                },
                {
                    "method": "GET",
                    "uri": "/api/v1/auth/bootstrap?token=PRIVATE-TOKEN",
                    "status": 503,
                    "upstream_status": "503",
                },
            ],
        )

        html = summary["nginx_html"]
        self.assertEqual(html["requests"], 3)
        self.assertEqual(html["statuses"], {"200": 1, "500": 1, "503": 1})
        self.assertEqual(
            html["upstream_statuses"],
            {"200": 1, "500": 1, "502": 1, "503": 1},
        )
        self.assertEqual(
            html["by_status"]["500"]["request_time_ms"]["p50_ms"],
            500.0,
        )
        self.assertEqual(
            html["by_status"]["500"]["upstream_time_ms"]["p50_ms"],
            450.0,
        )
        self.assertEqual(
            html["by_status"]["503"]["upstream_statuses"],
            {"502": 1, "503": 1},
        )
        self.assertEqual(html["upstream_status_unknown_attempts"], 1)
        self.assertEqual(
            html["by_status"]["503"]["upstream_status_unknown_attempts"],
            1,
        )
        self.assertEqual(
            html["by_status"]["503"]["upstream_time_ms"]["p50_ms"],
            1400.0,
        )
        self.assertEqual(html["request_time_ms"]["p50_ms"], 1250.0)
        self.assertEqual(html["upstream_time_ms"]["p50_ms"], 1100.0)
        serialized = json.dumps(summary)
        for forbidden in (
            "private-slug",
            "another-private-slug",
            "third-private-slug",
            "PRIVATE-TOKEN",
        ):
            self.assertNotIn(forbidden, serialized)

    def test_nginx_api_summary_uses_safe_route_classes_and_statuses(self) -> None:
        summary = summarize_ssr_observability(
            [],
            [
                {
                    "request_id": "request-secret",
                    "cf_ray": "ray-secret",
                    "method": "GET",
                    "uri": "/api/v1/auth/bootstrap?token=secret",
                    "status": 200,
                    "request_time": "0.800",
                    "upstream_connect_time": "0.002",
                    "upstream_header_time": "0.400",
                    "upstream_time": "0.700",
                },
                {
                    "request_id": "request-secret-2",
                    "cf_ray": "-",
                    "method": "POST",
                    "uri": "/api/v1/tournaments/private-fixture/deadlock/ready-check/vote",
                    "status": 503,
                    "request_time": "0.010",
                    "upstream_connect_time": "0.001",
                    "upstream_header_time": "0.003",
                    "upstream_time": "0.009",
                },
                {
                    "method": "POST",
                    "uri": "/api/v1/tournaments/private-fixture/deadlock/ready-check/vote",
                    "status": 522,
                    "request_time": "30.000",
                    "upstream_connect_time": "5.000",
                    "upstream_header_time": "5.000",
                    "upstream_time": "30.000",
                },
            ],
        )

        api = summary["nginx_api"]
        self.assertEqual(api["requests"], 3)
        self.assertEqual(
            api["by_method_route"]["GET auth_bootstrap"]["request_time_ms"]["p50_ms"],
            800.0,
        )
        vote = api["by_method_route"]["POST ready_vote"]
        self.assertEqual(vote["statuses"], {"503": 1, "522": 1})
        self.assertEqual(vote["request_time_ms"]["p99_ms"], 29700.1)
        self.assertEqual(vote["upstream_connect_time_ms"]["p99_ms"], 4950.01)
        self.assertEqual(vote["upstream_header_time_ms"]["p99_ms"], 4950.03)
        self.assertEqual(vote["cf_ray_present"], 0)
        serialized = json.dumps(summary)
        self.assertNotIn("private-fixture", serialized)
        self.assertNotIn("request-secret", serialized)


if __name__ == "__main__":
    unittest.main()
