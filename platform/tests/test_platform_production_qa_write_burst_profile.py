import asyncio
from contextlib import nullcontext
import hashlib
import inspect
from io import BytesIO
import json
import unittest
from pathlib import Path
import shutil
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from tools import platform_prepare_external_vote_fixture as fixture
from tools import platform_production_qa
from tools.platform_production_qa import (
    HttpMetricsRecorder,
    HttpSample,
    SystemSampler,
    _attach_server_diagnostic_sample,
    burst_offsets,
    follow_up_read_counts,
    evaluate_write_burst_profiles,
    is_compact_mutation_response,
    summarize_bottleneck_evidence,
    summarize_request_perf_logs,
)


class ProductionQaWriteBurstProfileTests(unittest.TestCase):
    def test_system_summary_keeps_sample_window_when_postgres_has_active_queries(self) -> None:
        sampler = SystemSampler.__new__(SystemSampler)
        sampler.interval_seconds = 1.0
        sampler.samples = [
            {
                "cpu_per_core_percent": {"cpu0": 10.0},
                "memory_used_bytes": 100,
                "memory_total_bytes": 200,
                "swap_used_bytes": 0,
                "swap_total_bytes": 0,
                "load_average": {"1m": 0.1, "5m": 0.1, "15m": 0.1},
                "nginx_connections": {"established": 1},
                "postgres_tcp_connections": {"established": 2},
                "redis_connections": {"established": 3},
                "gunicorn": {"workers": 2},
                "postgres_cpu_percent": 4.0,
                "processes": {
                    "api": {
                        "process_count": 2,
                        "cpu_percent": 10.0,
                        "rss_bytes": 100,
                        "read_bytes_per_second": 0,
                        "write_bytes_per_second": 0,
                    }
                },
                "postgres_waits": {
                    "lock_waiters": 0,
                    "waiting_backends": 0,
                    "ungranted_locks": 0,
                    "max_waiting_query_ms": 10,
                    "max_lock_waiting_query_ms": 0,
                    "wait_state_counts": {"Lock": 1, "IO": 2},
                    "backend_connections": 4,
                    "backend_ownership": [
                        {"application_name": "oldsparky-api", "current": 2},
                        {"application_name": "oldsparky-worker", "current": 1},
                        {"application_name": "unknown", "current": 1},
                    ],
                },
                "celery_backlog": {
                    "deadlock-platform-high": 0,
                    "deadlock-platform-default": 0,
                    "deadlock-platform-low": 0,
                },
            }
        ]

        result = sampler.summary()

        self.assertEqual(result["samples"], 1)
        self.assertEqual(result["gunicorn_workers"]["last"], 2)
        self.assertEqual(result["postgres_waits"]["wait_state_counts"]["lock"]["max"], 1)
        self.assertEqual(result["postgres_waits"]["wait_state_counts"]["io"]["max"], 2)
        self.assertEqual(
            result["postgres_backend_ownership"]["api"]["max"],
            2,
        )
        self.assertEqual(
            result["postgres_backend_ownership"]["worker"]["last"],
            1,
        )
        self.assertEqual(result["postgres_backend_connections"]["max"], 4)
        self.assertEqual(
            sum(
                entry["max"]
                for entry in result["postgres_backend_ownership"].values()
            ),
            result["postgres_backend_connections"]["max"],
        )
        self.assertEqual(result["postgres_backend_ownership"]["other"]["max"], 1)
        self.assertTrue(result["postgres_backend_ownership_consistency"]["all_match"])

    def test_scoped_process_resources_preserve_reported_groups_and_skip_unclassified_io(self) -> None:
        labels = {
            "deadlock-api": (
                "python3",
                "gunicorn apps.platform_api.app.main:app",
            ),
            "deadlock-web": (
                "node",
                "node /platform/apps/platform_web/server.js",
            ),
            "deadlock-worker": (
                "celery",
                "celery -A apps.platform_worker.worker:celery_app worker",
            ),
            "postgresql": ("postgres", "postgres: platformdb idle"),
            "redis-server": ("redis-server", "redis-server 127.0.0.1:6379"),
            "nginx": ("nginx", "nginx: worker process"),
            "load-generator": (
                "python3",
                "python platform_production_qa.py --profile write-burst",
            ),
        }

        with tempfile.TemporaryDirectory() as temporary_directory:
            fake_proc = Path(temporary_directory) / "proc"
            fake_proc.mkdir()
            (fake_proc / "loadavg").write_text(
                "0.10 0.20 0.30 1/1 1\n", encoding="utf-8"
            )
            process_count = 189
            entries = list(labels.values()) + [
                ("python3", f"unrelated-task-{index}")
                for index in range(process_count - len(labels))
            ]

            def write_process(
                root: Path,
                pid: int,
                comm: str,
                cmdline: str,
                offset: int,
            ) -> None:
                child = root / str(pid)
                child.mkdir()
                stat_columns = ["S", "1"] + ["0"] * 9 + [str(min(10 + offset, 20)), "3"] + [
                    "0"
                ] * 6 + [str(100 + offset)]
                (child / "stat").write_text(
                    f"{pid} ({comm}) {' '.join(stat_columns)}\n",
                    encoding="utf-8",
                )
                (child / "comm").write_text(comm + "\n", encoding="utf-8")
                (child / "cmdline").write_bytes(cmdline.encode() + b"\0")
                (child / "io").write_text(
                    f"read_bytes: {100 + offset}\nwrite_bytes: {200 + offset}\n",
                    encoding="utf-8",
                )
                (child / "status").write_text(
                    f"Name:\t{comm}\nVmRSS:\t{10 + offset} kB\n",
                    encoding="utf-8",
                )

            for offset, (comm, cmdline) in enumerate(entries):
                pid = 1000 + offset
                write_process(fake_proc, pid, comm, cmdline, offset)

            original_path = Path
            def path_factory(value: str | Path) -> Path:
                raw_path = str(value)
                if raw_path == "/proc":
                    return fake_proc
                if raw_path.startswith("/proc/"):
                    return fake_proc / raw_path.removeprefix("/proc/")
                return original_path(value)
            with (
                patch.object(platform_production_qa, "Path", new=path_factory),
                patch.object(platform_production_qa, "read_boot_time_epoch", return_value=1_000.0),
                patch.object(
                    platform_production_qa,
                    "read_process_io",
                    wraps=platform_production_qa.read_process_io,
                ) as read_io,
                patch.object(
                    platform_production_qa,
                    "read_process_rss_bytes",
                    wraps=platform_production_qa.read_process_rss_bytes,
                ) as read_rss,
            ):
                full = platform_production_qa.iter_processes()
                self.assertEqual(read_io.call_count, process_count)
                self.assertEqual(read_rss.call_count, process_count)

                read_io.reset_mock()
                read_rss.reset_mock()
                scoped = platform_production_qa.iter_processes(
                    resource_metrics_for_labels=frozenset(
                        platform_production_qa.PROCESS_LABELS
                    )
                )
                self.assertEqual(read_io.call_count, len(labels))
                self.assertEqual(read_rss.call_count, len(labels))

                original_iter_processes = platform_production_qa.iter_processes

                def sample_twice(*, collect_all_process_resources: bool) -> list[dict[str, object]]:
                    original_api_process = fake_proc / "1000"
                    replacement_api_process = fake_proc / "2000"
                    if replacement_api_process.exists():
                        shutil.rmtree(replacement_api_process)
                    if not original_api_process.exists():
                        write_process(
                            fake_proc,
                            1000,
                            *labels["deadlock-api"],
                            0,
                        )
                    reads = 0

                    def sample_iter_processes(**kwargs: object) -> list[dict[str, object]]:
                        nonlocal reads
                        reads += 1
                        if reads == 2:
                            shutil.rmtree(original_api_process)
                            write_process(
                                fake_proc,
                                2000,
                                *labels["deadlock-api"],
                                2000,
                            )
                        if collect_all_process_resources:
                            return original_iter_processes()
                        return original_iter_processes(
                            resource_metrics_for_labels=frozenset(
                                platform_production_qa.PROCESS_LABELS
                            )
                        )

                    sampler = SystemSampler.__new__(SystemSampler)
                    sampler.interval_seconds = 1.0
                    sampler.samples = []
                    sampler._task = None
                    sampler._previous_cpu = None
                    sampler._previous_cpu_steal = None
                    sampler._previous_postgres_ticks = None
                    sampler._previous_process_groups = None
                    sampler._previous_monotonic = None
                    sampler._api_port = 8010
                    sampler._celery_redis = None

                    async def sample_twice_async() -> None:
                        await sampler.sample()
                        await sampler.sample()

                    with (
                        patch.object(
                            platform_production_qa,
                            "iter_processes",
                            side_effect=sample_iter_processes,
                        ),
                        patch.object(
                            platform_production_qa,
                            "time",
                            new=SimpleNamespace(monotonic=iter((10.0, 11.0)).__next__),
                        ),
                        patch.object(
                            platform_production_qa,
                            "read_cpu_totals",
                            side_effect=(
                                {"cpu0": (100, 20)},
                                {"cpu0": (120, 22)},
                            ),
                        ),
                        patch.object(
                            platform_production_qa,
                            "read_cpu_steal_ticks",
                            side_effect=({"cpu0": 1}, {"cpu0": 2}),
                        ),
                        patch.object(
                            platform_production_qa,
                            "read_meminfo",
                            return_value={
                                "MemTotal": 1_000_000,
                                "MemAvailable": 400_000,
                                "SwapTotal": 100_000,
                                "SwapFree": 80_000,
                            },
                        ),
                        patch.object(
                            platform_production_qa,
                            "read_tcp_connection_counts",
                            side_effect=lambda _port: {"total": 3, "established": 2},
                        ),
                        patch.object(
                            platform_production_qa,
                            "read_tcp_socket_states",
                            return_value={"established": 2, "listen": 1},
                        ),
                        patch.object(
                            platform_production_qa,
                            "read_tcp_listen_counters",
                            return_value={"ListenOverflows": 0, "ListenDrops": 0},
                        ),
                        patch.object(
                            platform_production_qa,
                            "read_conntrack_utilization",
                            return_value={"available": True, "current": 2, "max": 10, "percent": 20.0},
                        ),
                        patch.object(
                            platform_production_qa,
                            "sample_postgres_waits",
                            new=AsyncMock(return_value={"lock_waiters": 0}),
                        ),
                        patch.object(
                            SystemSampler,
                            "celery_backlog",
                            new=AsyncMock(return_value={"deadlock-platform-default": 0}),
                        ),
                    ):
                        asyncio.run(sample_twice_async())
                    return sampler.samples

                full_sampler_samples = sample_twice(collect_all_process_resources=True)
                scoped_sampler_samples = sample_twice(collect_all_process_resources=False)
                self._check_hosted_tcp_snapshot(fake_proc)
                asyncio.run(self._check_hosted_sampler())

            self.assertEqual(len(full), process_count)
            self.assertEqual(len(scoped), process_count)
            self.assertEqual(
                platform_production_qa.process_group_snapshot(full),
                platform_production_qa.process_group_snapshot(scoped),
            )
            self.assertEqual(
                platform_production_qa.process_cpu_total(
                    full, platform_production_qa.is_postgres_process
                ),
                platform_production_qa.process_cpu_total(
                    scoped, platform_production_qa.is_postgres_process
                ),
            )
            self.assertEqual(
                platform_production_qa.gunicorn_counts(full),
                platform_production_qa.gunicorn_counts(scoped),
            )
            self.assertEqual(len(full_sampler_samples), 2)
            self.assertEqual(len(scoped_sampler_samples), 2)
            for full_sample, scoped_sample in zip(
                full_sampler_samples, scoped_sampler_samples, strict=True
            ):
                self.assertEqual(
                    {key: value for key, value in full_sample.items() if key != "timestamp"},
                    {key: value for key, value in scoped_sample.items() if key != "timestamp"},
                )
            api_lifecycle = scoped_sampler_samples[1]["process_lifecycle"]["deadlock-api"]
            self.assertEqual(api_lifecycle["new_processes"], [2000])
            self.assertEqual(api_lifecycle["missing_processes"], [1000])
            self.assertEqual(api_lifecycle["new_process_starts"][0]["pid"], 2000)
            for process in scoped:
                self.assertEqual(
                    set(process),
                    {
                        "pid",
                        "ppid",
                        "comm",
                        "cmdline",
                        "utime",
                        "stime",
                        "start_time_ticks",
                        "start_time",
                        "rss_bytes",
                        "read_bytes",
                        "write_bytes",
                    },
                )
                if platform_production_qa.process_label(process) is None:
                    self.assertEqual(
                        (process["rss_bytes"], process["read_bytes"], process["write_bytes"]),
                        (0, 0, 0),
                    )

    def _check_hosted_tcp_snapshot(self, proc: Path) -> None:
        (proc / "stat").write_text("cpu0 1 2 3 4 5 6 7 8\n", encoding="utf-8")
        (proc / "meminfo").write_text("MemTotal: 500 kB\nMemAvailable: 100 kB\n", encoding="utf-8")
        net = proc / "net"
        net.mkdir()
        tcp, tcp6 = net / "tcp", net / "tcp6"
        tcp.write_text(
            "header\nshort row\n0: 00000000:0050 00000000:0000 0a\n"
            "1: 0100007F:1f4a 0100007F:1538 01\n2: 0100007F:1538 0100007F:1F4A 06\n",
            encoding="utf-8",
        )
        tcp6.write_text(
            "header\n0: 00000000000000000000000000000000:18EB x 01\n"
            "1: ::1:1F4A x 0B\n2: ::1:AAAA x FF\n", encoding="utf-8",
        )
        original_read = Path.read_text
        reads = []

        def audited_read(path, *args, **kwargs):
            reads.append(path)
            return original_read(path, *args, **kwargs)

        states = {"closing": 1, "established": 2, "listen": 1, "other": 1, "time_wait": 1}
        self.assertEqual(platform_production_qa.read_tcp_socket_states(), states)
        for port in (8010, 5432, 9999):
            ports = {"nginx": 80, "api": port, "postgres_tcp": 5432, "redis": 6379}
            expected = {
                f"{label}_connections": platform_production_qa.read_tcp_connection_counts(value)
                for label, value in ports.items()
            }
            expected["tcp_socket_states"] = states
            reads.clear()
            with patch.object(Path, "read_text", audited_read):
                self.assertEqual(platform_production_qa.read_hosted_tcp_snapshot(port), expected)
            self.assertCountEqual(reads, [tcp, tcp6])
        with patch.object(Path, "read_text", side_effect=OSError):
            self.assertEqual(platform_production_qa.read_tcp_socket_states(), {})
            with self.assertRaises(OSError):
                platform_production_qa.read_hosted_tcp_snapshot(8010)
        tcp6.unlink()
        self.assertEqual(
            platform_production_qa.read_hosted_tcp_snapshot(8010)["redis_connections"],
            {"total": 0, "established": 0},
        )

    async def _check_hosted_sampler(self) -> None:
        loop = asyncio.get_running_loop()
        owner = threading.get_ident()
        original = platform_production_qa.read_hosted_proc_snapshot
        settings = SimpleNamespace(platform_api_port=8010, platform_celery_broker_url="unused")
        callbacks = []

        def observe(*_args):
            self.assertEqual(threading.get_ident(), owner)
            callbacks.append("cpu")

        def duration(start, end):
            self.assertEqual(threading.get_ident(), owner)
            self.assertLessEqual(start, end)
            callbacks.append("duration")

        async def sample_async():
            self.assertIs(asyncio.get_running_loop(), loop)
            callbacks.append("async")
            return {}

        with (
            patch.object(platform_production_qa, "get_settings", return_value=settings),
            patch.object(platform_production_qa, "from_url", return_value=AsyncMock()),
            patch.object(platform_production_qa, "sample_postgres_waits", sample_async),
            patch.object(SystemSampler, "celery_backlog", new=AsyncMock(side_effect=sample_async)),
        ):
            baseline = SystemSampler(interval_seconds=1)
            with patch.object(platform_production_qa, "read_hosted_proc_snapshot") as unused:
                await baseline.sample()
                unused.assert_not_called()
            await baseline.stop()

            for stopping in (False, True):
                entered = asyncio.Event()
                release = threading.Event()
                callbacks.clear()
                sampler = SystemSampler(interval_seconds=1)
                sampler.observe_cpu = observe
                sampler.enable_hosted_sampling(duration)

                def blocked(port):
                    self.assertNotEqual(threading.get_ident(), owner)
                    loop.call_soon_threadsafe(entered.set)
                    self.assertTrue(release.wait(5))
                    return original(port)

                with (
                    patch.object(platform_production_qa, "read_hosted_proc_snapshot", blocked),
                    patch.object(asyncio, "to_thread", wraps=asyncio.to_thread) as submitted,
                ):
                    if stopping:
                        await sampler.start()
                    else:
                        first = asyncio.create_task(sampler.sample())
                    try:
                        await asyncio.wait_for(entered.wait(), 5)
                        queued = asyncio.create_task(sampler.sample())
                        await asyncio.sleep(0)
                        if stopping:
                            stop = asyncio.create_task(sampler.stop())
                        else:
                            first.cancel()
                            await asyncio.sleep(0)
                            first.cancel()
                        await asyncio.sleep(0)
                        self.assertEqual(submitted.await_count, 1)
                        self.assertFalse(queued.done())
                        self.assertFalse((stop if stopping else first).done())
                        self.assertEqual((callbacks, sampler.samples, sampler._previous_cpu), ([], [], None))
                    finally:
                        release.set()
                    if stopping:
                        await asyncio.wait_for(stop, 5)
                    else:
                        with self.assertRaises(asyncio.CancelledError):
                            await asyncio.wait_for(first, 5)
                    await asyncio.wait_for(queued, 5)
                    self.assertEqual(submitted.await_count, 1 if stopping else 2)
                    if stopping:
                        self.assertEqual((callbacks, sampler.samples, sampler._previous_cpu), ([], [], None))
                    else:
                        self.assertCountEqual(callbacks, ["cpu", "duration", "async", "async"])
                        self.assertEqual(len(sampler.samples), 1)
                        self.assertEqual(
                            {k: v for k, v in sampler.samples[0].items() if k != "timestamp"},
                            {k: v for k, v in baseline.samples[0].items() if k != "timestamp"},
                        )
                        await sampler.stop()

    def test_burst_offsets_are_even_and_do_not_exceed_window(self) -> None:
        offsets = burst_offsets(count=5, spread_seconds=10)

        self.assertEqual(offsets, [0.0, 2.0, 4.0, 6.0, 8.0])
        self.assertEqual(burst_offsets(count=0, spread_seconds=10), [])
        self.assertEqual(burst_offsets(count=2, spread_seconds=0), [0.0, 0.0])

    def test_compact_mutation_response_rejects_nested_payloads(self) -> None:
        self.assertTrue(
            is_compact_mutation_response(
                {"id": "participant", "status": "registered", "changed": True},
                max_fields=3,
            )
        )
        self.assertFalse(
            is_compact_mutation_response(
                {"id": "participant", "workspace": {"participants": []}},
                max_fields=3,
            )
        )

    def test_http_summary_can_isolate_one_burst_phase(self) -> None:
        recorder = HttpMetricsRecorder()
        recorder.record(
            phase="write_join_burst_10s",
            method="POST",
            path="/tournaments/{slug}/join",
            status_code=201,
            elapsed_seconds=0.1,
            ok=True,
            started_at=1.0,
            finished_at=1.1,
            response_bytes=200,
        )
        recorder.record(
            phase="write_join_burst_30s",
            method="POST",
            path="/tournaments/{slug}/join",
            status_code=201,
            elapsed_seconds=0.2,
            ok=True,
            started_at=2.0,
            finished_at=2.2,
            response_bytes=220,
        )

        summary = recorder.summary(phases={"write_join_burst_10s"})

        self.assertEqual(summary["scope"], "full_population")
        self.assertEqual(summary["requests"], 1)
        self.assertEqual(summary["overall"]["p95_ms"], 100.0)
        self.assertEqual(summary["overall"]["response_bytes"]["max_bytes"], 200)

    def test_follow_up_counts_only_requested_phases(self) -> None:
        samples = [
            HttpSample(
                phase="write_ready_burst_5s_followup",
                method="GET",
                path="/tournaments/{slug}/deadlock/ready-check",
                status_code=200,
                elapsed_ms=10,
                ok=True,
                started_at=1,
                finished_at=1.01,
                response_bytes=100,
            ),
            HttpSample(
                phase="write_ready_setup",
                method="GET",
                path="/tournaments/{slug}",
                status_code=200,
                elapsed_ms=10,
                ok=True,
                started_at=2,
                finished_at=2.01,
                response_bytes=100,
            ),
        ]

        counts = follow_up_read_counts(
            samples,
            phase_prefix="write_",
            phase_token="_followup",
        )

        self.assertEqual(
            counts,
            {"GET ready_check_state": 1},
        )

    def test_request_perf_summary_includes_method_and_response_bytes(self) -> None:
        summary = summarize_request_perf_logs(
            [
                "request_perf request_id=one method=POST path=/api/v1/tournaments/demo/join "
                "route=/api/v1/tournaments/{slug}/join status=201 total_ms=25.00 "
                "request_ms=25.00 db_sql_ms=8.00 sql_ms=8.00 sql_count=3 max_sql_ms=5.00 compute_ms=0.00 "
                "compute_blocks=0 response_bytes=320"
                " qa_phase=write_join_burst_10s"
            ],
            tournament_slug="demo",
        )

        route = summary["by_method_route"]["POST tournament_participants"]
        self.assertEqual(route["avg_sql_queries_per_request"], 3.0)
        self.assertEqual(route["response_bytes"]["max_bytes"], 320)
        self.assertEqual(
            summary["by_qa_phase"]["write_burst"]["requests"],
            1,
        )

    def test_request_perf_sampling_summary_preserves_legacy_rows_and_scope(
        self,
    ) -> None:
        summary = summarize_request_perf_logs(
            [
                "request_perf method=GET path=/api/v1/users/me status=200 "
                "request_ms=10.00 pool_checkout_wait_ms=1.00 "
                "request_perf_selection=interval "
                "request_perf_completion_count=16 request_perf_sample_interval=16",
                "request_perf method=GET path=/api/v1/users/me status=200 "
                "request_ms=20.00 pool_checkout_wait_ms=2.00 "
                "request_perf_selection=trigger_and_interval "
                "request_perf_completion_count=32 request_perf_sample_interval=16",
                # Pre-sampler rows remain parseable and contribute their real
                # measurements without being assigned synthetic selection data.
                "request_perf method=GET path=/api/v1/users/me status=200 "
                "request_ms=30.00 pool_checkout_wait_ms=3.00",
            ],
            tournament_slug=None,
        )

        self.assertEqual(summary["scope"]["kind"], "diagnostic_sample")
        self.assertEqual(summary["scope"]["full_population_source"], "http_client")
        self.assertEqual(summary["logged_requests"], 3)
        self.assertEqual(summary["pool_checkout_wait_ms"]["count"], 3)
        self.assertEqual(
            summary["request_perf_sampling"],
            {
                "selection_reason_counts": {
                    "interval": 1,
                    "trigger_and_interval": 1,
                },
                "annotated_rows": 2,
                "interval_selected_rows": 2,
                "sample_interval": 16,
            },
        )

    def test_request_perf_summary_projects_user_account_read_model_timings(self) -> None:
        summary = summarize_request_perf_logs(
            [
                "request_perf method=GET path=/api/v1/users/me status=200 "
                "request_ms=25.00 sql_count=2 pool_connection_hold_ms=18.00 "
                "redis_read_model_models=user_account "
                "redis_read_model_outcomes=write_error "
                "redis_read_model_get_ms=1.25 "
                "redis_read_model_build_ms=8.50 "
                "redis_read_model_set_ms=2.75 "
                "redis_read_model_payload_bytes=0 "
                "redis_read_model_revisions=-"
            ],
            tournament_slug=None,
        )

        model = summary["redis_read_models"]
        self.assertEqual(model["events"], 1)
        self.assertEqual(model["by_model"], {"user_account": 1})
        self.assertEqual(model["by_outcome"], {"write_error": 1})
        self.assertEqual(model["get_ms"]["max_ms"], 1.25)
        self.assertEqual(model["build_ms"]["max_ms"], 8.5)
        self.assertEqual(model["set_ms"]["max_ms"], 2.75)

    def test_request_perf_summary_exposes_ready_vote_spans(self) -> None:
        summary = summarize_request_perf_logs(
            [
                "request_perf request_id=one method=POST path=/api/v1/tournaments/demo/deadlock/ready-check/vote "
                "route=/{slug}/deadlock/ready-check/vote status=200 total_ms=40.00 sql_ms=20.00 "
                "sql_count=3 max_sql_ms=10.00 compute_ms=2.00 compute_blocks=1 response_bytes=180 "
                "pool_wait_ms=3.00 qa_phase=write_ready_burst_5s "
                "ready_vote_auth_ms=4.00 ready_vote_checkout_count=1 ready_vote_checkout_ms=5.00 "
                "ready_vote_admission_inflight=3 ready_vote_admission_limit=4 "
                "ready_vote_admission_wait_ms=1.00 ready_vote_admitted_total=12 "
                "ready_vote_shed_total=2 ready_vote_controller_limit_changes=3 "
                "ready_vote_controller_state=pressure "
                "ready_vote_cpu_pressure=81.50 ready_vote_pool_wait_ms=3.00 "
                "ready_vote_cpu_monitor_sample_ms=0.12 ready_vote_cpu_monitor_samples=20 "
                "ready_vote_preflight_ms=6.00 ready_vote_upsert_ms=7.00 "
                "ready_vote_commit_ms=2.00 ready_vote_response_ms=0.10",
                "request_perf request_id=two method=POST path=/api/v1/tournaments/other/deadlock/ready-check/vote "
                "route=/{slug}/deadlock/ready-check/vote status=200 total_ms=60.00 sql_ms=30.00 "
                "sql_count=4 max_sql_ms=15.00 compute_ms=3.00 compute_blocks=1 response_bytes=190 "
                "ready_vote_checkout_count=5 ready_vote_admission_inflight=7 ready_vote_admission_limit=8 "
                "ready_vote_admitted_total=24 ready_vote_shed_total=4 ready_vote_controller_limit_changes=6 "
                "ready_vote_cpu_pressure=91.50 ready_vote_cpu_monitor_samples=40",
            ],
            tournament_slug="demo",
        )

        ready_vote = summary["by_route"]["ready_vote"]["ready_vote"]
        self.assertEqual(summary["scope"]["kind"], "diagnostic_sample")
        self.assertEqual(ready_vote["ready_vote_auth_ms"]["avg_ms"], 4.0)
        self.assertEqual(ready_vote["ready_vote_checkout_count"]["avg_ms"], 3.0)
        self.assertEqual(ready_vote["ready_vote_checkout_ms"]["avg_ms"], 5.0)
        self.assertEqual(ready_vote["ready_vote_admission_limit"]["avg_ms"], 6.0)
        self.assertEqual(ready_vote["ready_vote_cpu_pressure"]["avg_ms"], 86.5)
        self.assertEqual(ready_vote["ready_vote_cpu_monitor_samples"]["avg_ms"], 30.0)
        self.assertEqual(
            summary["by_route"]["ready_vote"]
            ["ready_vote_controller_state_counts"],
            {"pressure": 1},
        )
        self.assertEqual(ready_vote["ready_vote_commit_ms"]["p95_ms"], 2.0)
        self.assertEqual(
            summary["ready_vote_cpu_pressure_percent"],
            {
                "sample_count": 2,
                "avg_percent": 86.5,
                "p50_percent": 86.5,
                "p95_percent": 91.0,
                "p99_percent": 91.4,
                "max_percent": 91.5,
            },
        )
        self.assertEqual(
            summary["ready_vote_count_metrics"]["ready_vote_checkout_count"],
            {
                "sample_count": 2,
                "avg_count": 3.0,
                "p50_count": 3.0,
                "p95_count": 4.8,
                "p99_count": 4.96,
                "max_count": 5.0,
            },
        )
        self.assertEqual(
            summary["by_route"]["ready_vote"]["ready_vote_cpu_pressure_percent"]["sample_count"],
            2,
        )
        self.assertEqual(
            summary["by_route"]["ready_vote"]["ready_vote_count_metrics"]
            ["ready_vote_admission_limit"]["max_count"],
            8.0,
        )
        self.assertIs(summary["legacy_ready_vote_fields_deprecated"], True)
        self.assertEqual(ready_vote["ready_vote_cpu_pressure"]["avg_ms"], 86.5)
        self.assertNotIn("ready_vote_counter_ms", ready_vote)
        self.assertNotIn("ready_vote_db_checkout_ms", ready_vote)

    def test_external_http_summary_marks_full_population(self) -> None:
        recorder = HttpMetricsRecorder()
        self.assertEqual(recorder.summary()["scope"], "full_population")
        asyncio.run(self._check_private_setup())

    async def _check_private_setup(self):
        # Patch the producer's actual class even when both import paths exist.
        qa_type = fixture.ProductionQa
        qa_module = inspect.getmodule(qa_type)
        ids = [str(uuid4()) for _ in range(28)]
        tournaments = [str(uuid4()), str(uuid4())]
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(fixture.lifecycle, "ROOT", Path(directory)),
            patch.object(fixture.os, "geteuid", return_value=0),
            patch.object(fixture, "_private_owner", return_value=True),
            patch.dict(fixture.os.environ),
            patch.object(fixture, "load_env_file") as load,
            patch.object(fixture, "session_factory", side_effect=AssertionError("unexpected fixture DB")),
            patch.object(qa_module, "session_factory", side_effect=AssertionError("unexpected QA DB")),
            patch.object(qa_module, "from_url"),
            patch.object(qa_module.httpx, "AsyncClient", side_effect=AssertionError("unexpected HTTP")),
        ):
            root = Path(directory) / "gha-42" / "external-vote"
            root.parent.mkdir(mode=0o700)
            intent_path = root.parent / "private-ready-attempt.json"
            control_id = str(uuid4())
            args = SimpleNamespace(
                origin=fixture.PUBLIC_ORIGIN, local_origin=fixture.LOCAL_API_ORIGIN,
                private_ready=["42", "1", "c" * 64],
                report_path=root / "external-vote.json", manifest_path=root / "manifest.json",
                env_file=root / "env", tournament_count=2, users_per_tournament=14,
                concurrency=3, http_timeout=1, runner_sha="b" * 40,
            )
            for invalid in (
                {"private_ready": []}, {"private_ready": True}, {"private_ready": ["42", "2", "c" * 64]},
                {"private_ready": ["43", "1", "c" * 64]}, {"private_ready": ["42", "1", "x" * 64]},
                {"runner_sha": None}, {"fixture_schedule": fixture.READ_MIX_SCHEDULE_PROFILE},
                {"lifecycle": ["1", "1", "x"]}, {"verify_lifecycle": True},
                {"manifest_path": root / "other.json"}, {"users_per_tournament": 13},
            ):
                with self.assertRaises(fixture.QaFailure):
                    await fixture.prepare(SimpleNamespace(**{**vars(args), **invalid}))
            load.assert_not_called()
            control = b"Control@example.org\n"
            for raw, matches in (
                (b"", None), (b"\n", None), (control[:-1], None), (control + control, None),
                (b" control@example.org\n", None), (b"control@example.org\r\n", None),
                (b"\xff@example.org\n", None), (b"x" * 512, None), (b"not-an-address\n", None),
                (b"preprod2609012009294e7a-organizer@example.com\n", None),
                (b"QA2609012009294E7A-P00001@example.com\n", None),
                (b"roster01+liveqa-123456@example.org\n", None),
                (control, 0), (control, 2),
            ):
                stream = BytesIO(raw)
                db = SimpleNamespace(
                    scalar=AsyncMock(return_value=True), add=Mock(), commit=AsyncMock(),
                    scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [control_id] * (matches or 0))),
                )
                with (
                    patch.object(fixture.sys, "stdin", SimpleNamespace(buffer=stream)),
                    patch.object(fixture, "session_factory", lambda: lambda: nullcontext(db)),
                    patch.object(qa_type, "new_client") as new_client,
                    self.assertRaises(fixture.QaFailure) as caught,
                ):
                    await fixture.prepare(args)
                self.assertEqual(stream.tell(), min(len(raw), 256))
                self.assertEqual(db.scalar.await_count, int(matches is not None))
                self.assertEqual(db.scalars.await_count, int(matches is not None))
                self.assertEqual(str(caught.exception), "Private Ready Check fixture preparation failed")
                self.assertIsNone(caught.exception.__context__)
                db.add.assert_not_called()
                db.commit.assert_not_awaited()
                new_client.assert_not_awaited()
                self.assertFalse(root.exists())
                self.assertFalse(intent_path.exists())
            for busy in (True, False):
                db = SimpleNamespace(
                    scalar=AsyncMock(side_effect=[not busy, None]), add=Mock(),
                    scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [control_id])),
                    commit=AsyncMock(side_effect=TimeoutError("commit acknowledgement unavailable")),
                )
                with (
                    patch.object(fixture.sys, "stdin", SimpleNamespace(buffer=BytesIO(control))),
                    patch.object(fixture, "session_factory", lambda: lambda: nullcontext(db)),
                    patch.object(qa_type, "new_client") as new_client,
                    self.assertRaises(fixture.QaFailure),
                ):
                    await fixture.prepare(args)
                locked = db.scalar.await_args_list[0].args[0].compile(dialect=postgresql.dialect())
                self.assertIn("pg_try_advisory_xact_lock", str(locked))
                digest = hashlib.sha256(b"oldsparky:retained-load:42").digest()
                self.assertEqual(list(locked.params.values()), [int.from_bytes(digest[:8], "big", signed=True)])
                self.assertEqual(db.commit.await_count, int(not busy))
                self.assertEqual(db.add.call_count, int(not busy))
                self.assertEqual(root.exists(), not busy)
                self.assertEqual(intent_path.exists(), not busy)
                new_client.assert_not_awaited()
            self.assertEqual(list(root.iterdir()), [])
            original = intent_path.read_bytes()
            root.rmdir()
            with self.assertRaises(fixture.QaFailure):
                await fixture.prepare(args)
            self.assertEqual(intent_path.read_bytes(), original)
            intent_path.unlink()
            for failure in ("visibility", "owner", "missing", "transport", "join", None):
                requests, snapshots, sql = [], [], []
                control_checks = []
                db = SimpleNamespace(commit=AsyncMock())

                def add(row):
                    intent = json.loads(intent_path.read_bytes())
                    self.assertEqual(intent["preprod_run_id"], row.id)
                    self.assertEqual(intent["control_user_id"], control_id)
                    self.assertEqual(intent["marker"], row.marker)
                    self.assertEqual(intent["report_path"], str(args.report_path))
                    self.assertEqual(intent_path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(root.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(list(root.iterdir()), [])
                    db.run = row
                    row.report = json.loads(json.dumps(row.report))
                    snapshots.append(dict(row.report))

                async def scalars(statement):
                    compiled = statement.compile(dialect=postgresql.dialect())
                    self.assertIn("lower(platform.users.email)", str(compiled))
                    control_checks.append([v for v in compiled.params.values() if isinstance(v, str)])
                    return SimpleNamespace(all=lambda: [control_id])

                async def scalar(statement):
                    compiled = statement.compile(dialect=postgresql.dialect())
                    if "pg_try_advisory_xact_lock" in str(compiled):
                        return True
                    if statement.is_update:
                        sql.append(str(compiled))
                        delta, = [value for value in compiled.params.values() if isinstance(value, dict)]
                        db.run.report.update(delta)
                        db.run.created_users = db.run.report["created_users"]
                        db.run.tournaments_created = len(db.run.report["tournament_ids"])
                        snapshots.append(dict(db.run.report))
                        return db.run.id
                    return db.run if "FOR UPDATE" in str(compiled) else None

                db.add, db.scalar, db.scalars = add, scalar, scalars
                db.execute = AsyncMock(return_value=[
                    (uid, role) for uid in ids[::14] for role in ("player", "authenticated_user")
                ])

                async def seed(qa, *, private_user_checkpoint):
                    qa.user_ids.extend(ids)
                    qa.session_tokens_by_user_id.update({uid: f"session-{uid}" for uid in ids})
                    qa.csrf_tokens_by_user_id.update({uid: f"csrf-{uid}" for uid in ids})
                    await private_user_checkpoint(db, 0)
                    qa.report["created_users"] = len(ids)
                    return [{"id": uid} for uid in ids]

                async def request(method, path, *, headers, json):
                    requests.append((method, path, headers["Cookie"], json))
                    status, payload = (200 if method == "PATCH" else 201), {}
                    if path == "/tournaments":
                        index = db.run.tournaments_created
                        payload = {
                            "id": tournaments[index], "slug": json["name"].lower(),
                            "status": "registration_closed", "visibility": "invite_only",
                            "organizer_user_id": ids[index * 14], "invite_code": json["invite_code"],
                        }
                        if failure == "visibility":
                            payload["visibility"] = "public"
                        elif failure == "owner":
                            payload["organizer_user_id"] = ids[1]
                        elif failure == "missing":
                            payload = None
                        elif failure == "transport":
                            raise TimeoutError(json["invite_code"])
                    if failure == "join" and path.endswith("/join"):
                        status, payload = 403, {"detail": json["invite_code"]}
                    return SimpleNamespace(
                        status_code=status, headers={}, content=str(payload).encode(), json=lambda: payload,
                    )

                client = SimpleNamespace(request=request, aclose=AsyncMock())
                with (
                    patch.object(fixture.sys, "stdin", SimpleNamespace(buffer=BytesIO(control))),
                    patch.object(fixture, "session_factory", lambda: lambda: nullcontext(db)),
                    patch.object(qa_type, "new_client", return_value=client),
                    patch.object(qa_type, "bulk_register_scale_users", seed),
                    patch.object(qa_type, "preseed_csrf_tokens"),
                    patch.object(qa_type, "grant_tournament_permissions") as grant,
                ):
                    if failure:
                        with self.assertRaises(fixture.QaFailure) as caught:
                            await fixture.prepare(args)
                        self.assertIsNone(caught.exception.__context__)
                        self.assertIsNone(caught.exception.__cause__)
                        self.assertEqual(str(caught.exception), "Private Ready Check fixture preparation failed")
                        self.assertFalse(args.manifest_path.exists())
                    else:
                        await fixture.prepare(args)
                    grant.assert_not_called()
                client.aclose.assert_awaited_once()
                self.assertEqual(control_checks, [["control@example.org"]])
                self.assertNotIn("control@example.org", json.dumps(snapshots).lower())
                self.assertNotIn(control_id, json.dumps(snapshots))
                self.assertNotIn("control@example.org", intent_path.read_text().lower())
                for file in root.glob("*.json"):
                    self.assertNotIn("control@example.org", file.read_text().lower())
                    self.assertNotIn(control_id, file.read_text())
                first = snapshots[0]
                self.assertEqual((first["created_users"], first["user_ids"], first["tournament_ids"]), (0, [], []))
                self.assertEqual(first["tournament_visibility"], "invite_only")
                self.assertEqual(first["external_vote"]["fixture_kind"], "external_ready_private_v1")
                self.assertEqual(first["runner_sha"], first["app_target_sha"])
                self.assertIsNone(first["source_binding_sha256"])
                self.assertEqual(snapshots[1]["user_ids"], ids)
                self.assertEqual(db.run.report, json.loads(args.report_path.read_text()))
                self.assertEqual(db.run.report["passed"], failure is None)
                creates = [row for row in requests if row[1] == "/tournaments"]
                self.assertEqual(len(creates), 1 if failure else 2)
                for *_, body in creates:
                    self.assertRegex(body["invite_code"], r"^[A-F0-9]{24}$")
                    self.assertEqual(body["visibility"], "invite_only")
                    self.assertNotIn(body["invite_code"], json.dumps(snapshots))
                    for file in root.glob("*.json"):
                        self.assertNotIn(body["invite_code"], file.read_text())
                if failure:
                    self.assertEqual(db.run.tournaments_created, int(failure == "join"))
                    self.assertFalse(any(row[1].endswith("/start") for row in requests))
                    args.report_path.unlink()
                    (root / "fixture-timing.json").unlink()
                    root.rmdir()
                    intent_path.unlink()
                    continue
                self.assertEqual(len(requests), 2 * (1 + 1 + 14 + 1 + 1))
                self.assertEqual([row["tournament_ids"] for row in snapshots[2:]], [tournaments[:1], tournaments])
                self.assertEqual(sum(" || " in statement for statement in sql), 2)
                self.assertNotEqual(creates[0][3]["invite_code"], creates[1][3]["invite_code"])
                for index, (_, _, owner_cookie, body) in enumerate(creates):
                    cohort = ids[index * 14:(index + 1) * 14]
                    self.assertIn(cohort[0], owner_cookie)
                    joins = [row for row in requests if row[1] == f"/tournaments/{body['name'].lower()}/join"]
                    self.assertEqual(len(joins), len(cohort))
                    self.assertTrue(all(any(uid in row[2] for row in joins) for uid in cohort))
                    self.assertTrue(all(row[3] == {"entry_type": "solo", "invite_code": body["invite_code"]}
                                        for row in joins))
                manifest = json.loads(args.manifest_path.read_text())
                self.assertEqual(manifest["schema"], 2)
                self.assertEqual(set(manifest["tournaments"][0]), {"id", "slug", "user_count"})
                self.assertEqual([u["user_id"] for u in manifest["users"]], ids)
                with self.assertRaises(fixture.QaFailure):
                    await fixture.prepare(args)

            # Fill the producer's actual final report to the supported maximum.
            maximum = db.run.report
            maximum["external_vote"].update(tournament_count=40, users_per_tournament=500, manifest_user_count=20_000)
            maximum.update(
                requested_users=20_000, created_users=20_000, source_binding_sha256="a" * 64,
                user_ids=[f"00000000-0000-4000-8000-{i:012d}" for i in range(20_000)],
                tournament_ids=[str(uuid4()) for _ in range(40)],
            )
            fixture.atomic_write_json(args.report_path, maximum, mode=0o600, canonical=True)
            raw = args.report_path.read_bytes()
            self.assertLess(len(raw), 1_048_576)
            self.assertEqual(json.loads(raw), maximum)
            with self.assertRaises(json.JSONDecodeError):
                json.loads(raw[:-2])

    def test_nested_write_burst_server_reports_require_diagnostic_scope(self) -> None:
        server_by_phase = {
            "write_ready_burst_5s": {"requests": 2, "overall": {"count": 2}},
        }
        write_burst = {
            "profiles": [{"phase": "write_ready_burst_5s"}],
        }
        _attach_server_diagnostic_sample(write_burst, server_by_phase)

        self.assertEqual(write_burst["server_by_phase"]["scope"], "diagnostic_sample")
        self.assertEqual(write_burst["server_by_phase"]["by_phase"], server_by_phase)
        self.assertEqual(write_burst["profiles"][0]["server"]["scope"], "diagnostic_sample")
        self.assertEqual(write_burst["profiles"][0]["server"]["summary"], server_by_phase["write_ready_burst_5s"])

    def test_request_perf_summary_keeps_workspace_pressure_in_route_breakdown(self) -> None:
        summary = summarize_request_perf_logs(
            [
                "request_perf request_id=one method=GET path=/api/v1/tournaments/demo/workspace "
                "route=/tournaments/{slug}/workspace status=200 total_ms=125.00 sql_ms=80.00 "
                "diagnostic_activation=trace_absent "
                "sql_count=6 max_sql_ms=30.00 compute_ms=5.00 compute_blocks=1 "
                "workspace_auth_ms=3.00 workspace_tournament_base_ms=20.00 "
                "workspace_media_ms=4.00 workspace_access_ms=8.00 "
                "workspace_invite_ms=5.00 workspace_bracket_ms=10.00 "
                "workspace_ready_check_ms=12.00 workspace_serialization_ms=2.00 "
                "workspace_etag_ms=0.10 response_bytes=640 qa_phase=- pool_wait_ms=12.00",
                "request_perf request_id=two method=GET path=/api/v1/tournaments/demo/workspace "
                "route=/tournaments/{slug}/workspace status=200 total_ms=250.00 sql_ms=160.00 "
                "diagnostic_activation=secret@example.test "
                "sql_count=6 max_sql_ms=40.00 compute_ms=8.00 compute_blocks=1 "
                "workspace_auth_ms=4.00 workspace_tournament_base_ms=30.00 "
                "workspace_media_ms=5.00 workspace_access_ms=9.00 "
                "workspace_invite_ms=6.00 workspace_bracket_ms=11.00 "
                "workspace_ready_check_ms=13.00 workspace_serialization_ms=3.00 "
                "workspace_etag_ms=0.20 response_bytes=640 qa_phase=- pool_wait_ms=20.00",
            ],
            tournament_slug=None,
        )

        workspace = summary["by_method_route"]["GET tournament_workspace"]
        self.assertEqual(workspace["requests"], 2)
        self.assertEqual(workspace["total"]["p95_ms"], 243.75)
        self.assertEqual(workspace["avg_sql_queries_per_request"], 6.0)
        self.assertEqual(workspace["pool_checkout_wait_ms"]["p99_ms"], 19.92)
        self.assertEqual(workspace["workspace"]["workspace_auth_ms"]["avg_ms"], 3.5)
        self.assertEqual(workspace["workspace"]["workspace_bracket_ms"]["p95_ms"], 10.95)
        self.assertEqual(
            workspace["diagnostic_activation_counts"],
            {"other": 1, "trace_absent": 1},
        )

    def test_request_perf_summary_exposes_connection_hold_and_read_admission(self) -> None:
        summary = summarize_request_perf_logs(
            [
                "request_perf request_id=one method=GET path=/api/v1/users/me "
                "route=/users/me status=200 total_ms=900.00 request_ms=900.00 "
                "sql_ms=229.00 db_sql_ms=229.00 sql_count=5 max_sql_ms=100.00 "
                "compute_ms=10.00 compute_blocks=1 response_bytes=420 "
                "pool_checkout_wait_ms=100.00 pool_connection_hold_ms=900.00 "
                "pool_connection_hold_count=1 authenticated_read_admission_wait_ms=2.00 "
                "qa_phase=scale_external_read_mix_c64 pool_wait_ms=100.00"
            ],
            tournament_slug=None,
        )

        route = summary["by_route"]["users_me"]
        self.assertEqual(summary["pool_connection_hold_ms"]["avg_ms"], 900.0)
        self.assertEqual(route["pool_connection_hold_ms"]["avg_ms"], 900.0)
        self.assertEqual(summary["authenticated_read_admission_wait_ms"]["avg_ms"], 2.0)

    def test_request_perf_summary_exposes_auth_bootstrap_breakdown(self) -> None:
        summary = summarize_request_perf_logs(
            [
                "request_perf request_id=one method=GET path=/api/v1/auth/bootstrap "
                "route=/auth/bootstrap status=200 total_ms=900.00 request_ms=900.00 "
                "sql_ms=229.00 db_sql_ms=229.00 sql_count=2 max_sql_ms=130.00 "
                "compute_ms=10.00 compute_blocks=1 response_bytes=368 "
                "pool_checkout_wait_ms=100.00 pool_connection_hold_ms=600.00 "
                "auth_bootstrap_auth_query_ms=120.00 "
                "auth_bootstrap_avatar_query_ms=90.00 "
                "auth_bootstrap_response_build_ms=5.00",
            ],
            tournament_slug=None,
        )

        route = summary["by_route"]["auth_bootstrap"]
        self.assertEqual(
            route["auth_bootstrap"]["auth_bootstrap_auth_query_ms"]["avg_ms"],
            120.0,
        )
        self.assertEqual(
            route["auth_bootstrap"]["auth_bootstrap_avatar_query_ms"]["p95_ms"],
            90.0,
        )
        self.assertEqual(route["non_sql_after_pool_time"]["avg_ms"], 561.0)
        self.assertEqual(route["connection_after_sql_ms"]["avg_ms"], 371.0)
        self.assertEqual(summary["auth_bootstrap"]["auth_bootstrap_response_build_ms"]["avg_ms"], 5.0)

    def test_write_burst_acceptance_separates_target_budget(self) -> None:
        acceptance = evaluate_write_burst_profiles(
            [
                {
                    "name": "mixed",
                    "http": {"overall": {"p95_ms": 105, "p99_ms": 175}},
                    "system": {
                        "samples": 10,
                        "cpu_per_core": {
                            "cpu0": {"avg_percent": 32},
                            "cpu1": {"avg_percent": 29},
                        },
                        "postgres_waits": {
                            "max_lock_waiters": 0,
                            "max_lock_waiting_query_ms": 0,
                        },
                    },
                }
            ]
        )

        self.assertTrue(acceptance["healthy"])
        self.assertEqual(acceptance["failures"], [])

    def test_transient_cpu_peak_is_not_sustained_saturation(self) -> None:
        summary = summarize_bottleneck_evidence(
            http_summary={"by_phase": {}, "by_route": {}},
            server_summary={"by_route": {}},
            system_summary={
                "cpu_per_core": {
                    "cpu0": {"avg_percent": 25, "max_percent": 100},
                    "cpu1": {"avg_percent": 24, "max_percent": 100},
                },
                "load_average_1m": {"max": 1.5},
                "postgres_backend_connections": {"max": 40},
                "postgres_waits": {
                    "max_lock_waiters": 1,
                    "max_ungranted_locks": 0,
                    "max_lock_waiting_query_ms": 60,
                    "max_waiting_backends": 0,
                    "max_waiting_query_ms": 0,
                },
                "processes": {},
            },
        )

        self.assertFalse(summary["resource_flags"]["cpu_sustained_saturation"])
        self.assertTrue(summary["resource_flags"]["cpu_peak_saturation"])
        self.assertTrue(summary["resource_flags"]["postgres_lock_wait_observed"])
        self.assertFalse(summary["resource_flags"]["postgres_lock_contention"])
        self.assertNotIn(
            "cpu_or_python_serialization_saturation",
            summary["likely_bottleneck_classes"],
        )


if __name__ == "__main__":
    unittest.main()
