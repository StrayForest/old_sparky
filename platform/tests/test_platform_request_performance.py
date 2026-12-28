import asyncio
import inspect
import json
import logging
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from python_packages.platform_infra import db, performance, redis as redis_infra
from python_packages.platform_infra.logging import JsonUtcFormatter


class RequestPerformanceMiddlewareTests(unittest.TestCase):
    def settings(
        self,
        *,
        enabled: bool = True,
        log_mutations: bool = True,
        auth_bootstrap_log_enabled: bool = False,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            platform_perf_log_enabled=enabled,
            platform_perf_log_mutations=log_mutations,
            platform_perf_slow_request_ms=1000,
            platform_perf_slow_db_ms=500,
            platform_perf_sql_count_threshold=25,
            platform_perf_auth_bootstrap_log_enabled=auth_bootstrap_log_enabled,
        )

    def metrics(self, *, method: str) -> performance.RequestPerformanceMetrics:
        return performance.RequestPerformanceMetrics(
            request_id="request",
            method=method,
            path="/api/v1/tournaments/demo/join",
            started_at=perf_counter(),
            sql_query_count=3,
            sql_time_seconds=0.008,
            response_bytes=320,
        )

    def test_mutations_are_logged_below_slow_threshold(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/tournaments/{slug}/join")},
                self.metrics(method="POST"),
                201,
            )

        log_info.assert_called_once()
        rendered = log_info.call_args.args[0] % log_info.call_args.args[1:]
        self.assertIn("response_bytes=320 qa_phase=-", rendered)
        self.assertIn("pool_wait_ms=0.00 cf_ray=- client=-", rendered)
        self.assertNotIn("diagnostic_activation=", rendered)

    def test_fast_reads_are_not_logged_by_mutation_rule(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/tournaments/{slug}")},
                self.metrics(method="GET"),
                200,
            )

        log_info.assert_not_called()

    def test_fast_reads_are_logged_on_fixed_completion_interval(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            for _ in range(performance.REQUEST_PERF_SAMPLE_INTERVAL):
                middleware._log_if_slow(
                    {"route": SimpleNamespace(path="/tournaments/{slug}")},
                    self.metrics(method="GET"),
                    200,
                )

        log_info.assert_called_once()
        rendered = log_info.call_args.args[0] % log_info.call_args.args[1:]
        self.assertIn("request_perf_selection=interval", rendered)
        self.assertIn("request_perf_completion_count=16", rendered)
        self.assertIn("request_perf_sample_interval=16", rendered)
        self.assertNotIn("block_", rendered)
        self.assertNotIn("timing_", rendered)
        with self.subTest("mixed tagged and untagged traffic over three intervals"):
            self._assert_timing_blocks()
        with self.subTest("exclusive intervals, cancellation and nested dependencies"):
            asyncio.run(self._assert_phase_partition())

    async def _assert_phase_partition(self):
        now = 100.0
        session = db.AsyncSession()

        async def observe(receiver, *args, **kwargs):
            return receiver, args, kwargs

        for method in ("execute", "scalar", "scalars", "get", "refresh", "flush", "commit", "rollback", "close"):
            with self.subTest(method=method):
                self.assertEqual(
                    inspect.signature(getattr(db.AsyncSession, method)),
                    inspect.signature(getattr(db.SqlAlchemyAsyncSession, method)),
                )
                with patch.object(db.SqlAlchemyAsyncSession, method, observe):
                    self.assertEqual(await getattr(session, method)(1, value=2), (session, (1,), {"value": 2}))
        await session.close()

        @performance.timed_request_call("orm")
        async def query():
            nonlocal now
            now += 0.001
            with performance.measure_request_dependency("acquire"):
                now += 0.002
                with performance.measure_request_dependency("redis"):
                    now += 0.003
            raise asyncio.CancelledError

        @performance.timed_request_call("auth")
        async def auth():
            nonlocal now
            now += 0.003
            await query()

        with patch.object(performance, "perf_counter", side_effect=AssertionError):
            with self.assertRaises(asyncio.CancelledError):
                await auth()
        with patch.object(performance, "perf_counter", side_effect=lambda: now):
            token = performance.start_request_metrics("GET", "/test")
            try:
                metrics = performance.current_request_metrics()
                timer = metrics.lifecycle_timing = performance._LifecycleTiming(last_edge=now)
                now += 0.001
                with self.assertRaises(asyncio.CancelledError):
                    await auth()
                self.assertEqual(timer.active, {})
                timer.change("commit", 1, now)
                now += 0.004
                timer.change("close", 1, now)
                now += 0.001
                timer.change("commit", -1, now)
                now += 0.002
                values = timer.snapshot(metrics, now)
                timer.change("close", -1, now + 5)
                self.assertEqual(values["commit_us"], 5000)
                self.assertEqual(values["close_us"], 2000)
                self.assertEqual(values["auth_us"], 3000)
                self.assertEqual(values["orm_us"], 1000)
                self.assertAlmostEqual(values["io_union_ms"], 5)
                self.assertAlmostEqual(
                    sum(v for k, v in values.items() if k.endswith("_us")) / 1000 + values["io_union_ms"],
                    values["api_ms"],
                )
            finally:
                performance.reset_request_metrics(token)

    def _assert_tournament_profile_markers(self) -> None:
        profile = (
            Path(__file__).resolve().parents[1]
            / "performance/profiles/tournament-lifecycle-10k-v1.json"
        )
        phases = {item["name"] for item in json.loads(profile.read_text())["traffic"]["phases"]}
        self.assertEqual(phases, performance._LIFECYCLE_PHASES)
        name = b"x-platform-qa-phase"
        for phase in phases:
            scope = {"headers": [(name, phase.encode("ascii"))]}
            self.assertEqual(performance._request_phase(scope), (phase, True))
        for values in (
            [], [b"assignment_custom"], [b"score_round_7"], [b"ready_\xffvote"],
            [b"READY_VOTE"], [b"ready_vote", b"ready_vote"],
        ):
            scope = {"headers": [(name, value) for value in values]}
            self.assertFalse(performance._request_phase(scope)[1])

    def _assert_timing_blocks(self) -> None:
        now = 100.0

        async def app(_scope, _receive, send):
            nonlocal now
            if performance.current_request_metrics().lifecycle_timing:
                with performance.measure_request_dependency("redis"):
                    now += 0.003
            await send({"type": "http.response.start", "status": 200})
            await send({"type": "http.response.body", "body": b"ab", "more_body": True})
            await send({"type": "http.response.body", "body": b"c"})
            now += 0.003  # Teardown after the last body.

        async def send(message):
            nonlocal now
            if message["type"] == "http.response.body":
                now += 0.001

        async def run():
            middleware = performance.RequestPerformanceMiddleware(app)
            for index in range(1, 49):
                tagged = index in {1, 2, 32}
                await middleware({
                    "type": "http", "path": "/api/v1/test",
                    "method": "POST" if index in {1, 32} else "GET",
                    "headers": [(b"x-platform-qa-phase", b"score_round_1")] if tagged else [],
                }, None, send)

        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance, "perf_counter", side_effect=lambda: now),
            patch.object(performance.logger, "info") as info,
        ):
            asyncio.run(run())
        rows = []
        for call in info.call_args_list:
            record = logging.LogRecord(
                "platform.performance", logging.INFO, "", 0, call.args[0], call.args[1:], None
            )
            line = JsonUtcFormatter().format(record)
            self.assertLess(len(line.encode()), 4096)
            message = json.loads(line)["message"]
            rows.append(dict(token.split("=", 1) for token in message.split()[1:]))
        trigger, mixed, both, empty = rows
        self.assertEqual(trigger["timing_api_ms"], "8.000")
        self.assertEqual(trigger["timing_body_ms"], "5.000")
        self.assertEqual(trigger["timing_send_us"], "2000")
        self.assertEqual(trigger["timing_post_us"], "3000")
        self.assertNotIn("block_count", trigger)
        self.assertEqual(mixed["qa_phase"], "-")
        self.assertNotIn("timing_api_ms", mixed)
        self.assertEqual(mixed["block_count"], "16")
        self.assertEqual(mixed["block_span_ms"], "78.000")
        self.assertEqual(mixed["block_qa_count"], "2")
        self.assertEqual(mixed["block_api_ms"], "16.000")
        self.assertEqual(mixed["block_redis_ms"], "6.000")
        self.assertEqual(mixed["block_io_union_ms"], "6.000")
        self.assertEqual(mixed["block_response_bytes"], "6")
        self.assertEqual(mixed["block_body_count"], "2")
        self.assertEqual(mixed["block_post_us"], "6000")
        self.assertEqual(both["request_perf_selection"], "trigger_and_interval")
        self.assertEqual(both["request_perf_completion_count"], "32")
        self.assertEqual(both["block_api_ms"], both["timing_api_ms"])
        self.assertEqual(both["block_qa_count"], "1")
        self.assertNotIn("block_count", empty)

    def _assert_dependency_boundaries(self) -> None:
        callbacks = {}

        def listen(_target, event):
            return lambda callback: callbacks.setdefault(event, callback)

        with (
            patch.object(performance.event, "listens_for", side_effect=listen),
            patch.object(performance, "_instrumented_engine_ids", set()),
        ):
            performance.install_sqlalchemy_query_metrics(SimpleNamespace(pool=object()))

        record = SimpleNamespace(info={})
        with patch.object(performance, "perf_counter") as clock:
            callbacks["do_connect"](None, record, [], {})
            callbacks["connect"](None, record)
            clock.assert_not_called()

        async def exercise():
            nonlocal now
            context = SimpleNamespace(execution_options={"assignment_lock_stage": "guard"})
            error = SimpleNamespace(execution_context=context)
            args = (None, None, "private statement", {"private": 1}, context, False)
            pool = db.RequestTimingPool(creator=lambda: None)
            connection = object()

            def checkout():
                nonlocal now
                now += 0.001
                callbacks["do_connect"](None, record, [], {"private": 1})
                now += 0.002
                callbacks["connect"](connection, record)
                self.assertEqual(record.info, {})
                return connection

            with patch.object(db.AsyncAdaptedQueuePool, "connect", side_effect=checkout):
                self.assertIs(pool.connect(), connection)
            with patch.object(db.AsyncAdaptedQueuePool, "connect", side_effect=TimeoutError):
                with self.assertRaises(TimeoutError):
                    pool.connect()
            callbacks["handle_error"](SimpleNamespace(execution_context=None))
            callbacks["before_cursor_execute"](*args)
            now += 0.002
            client = redis_infra.from_url("redis://redis.invalid/0")
            with (
                patch.object(redis_infra.Redis, "execute_command", AsyncMock(side_effect=TimeoutError)),
                patch.object(redis_infra.Pipeline, "execute", AsyncMock(return_value=[1])) as execute,
            ):
                with self.assertRaises(TimeoutError):
                    await client.get("private key")
                async with client.pipeline(transaction=False, shard_hint="test") as pipe:
                    self.assertFalse(pipe.is_transaction)
                    self.assertEqual(pipe.shard_hint, "test")
                    pipe.get("private key")

                    async def finish_batch(*, raise_on_error):
                        nonlocal now
                        now += 0.004
                        return [1]

                    execute.side_effect = finish_batch
                    self.assertEqual(await pipe.execute(raise_on_error=False), [1])
                    execute.assert_awaited_once_with(raise_on_error=False)
            await client.aclose()
            callbacks["after_cursor_execute"](*args)
            callbacks["handle_error"](error)  # No second span after a completed execute.
            context.execution_options["assignment_lock_stage"] = "private"
            callbacks["before_cursor_execute"](*args)
            now += 0.001
            callbacks["handle_error"](error)

        now = 100.0
        token = performance.start_request_metrics("POST", "/test")
        try:
            metrics = performance.current_request_metrics()
            timing = metrics.lifecycle_timing = performance._LifecycleTiming(lock_sql=[])
            with patch.object(performance, "perf_counter", side_effect=lambda: now):
                asyncio.run(exercise())
            values = timing.snapshot(metrics, now)
            self.assertEqual(metrics.sql_query_count, 1)
            self.assertAlmostEqual(metrics.sql_time_seconds, 0.006)
            self.assertEqual(values["sql_count"], 2)
            self.assertEqual(timing.lock_sql, [
                (performance.LOCK_SQL_STAGES.index("guard"), 6000),
                (performance.LOCK_SQL_STAGES.index("other"), 1000),
            ])
            self.assertEqual(values["sql_errors"], 1)
            self.assertAlmostEqual(values["sql_ms"], 7)
            self.assertEqual(values["acquire_count"], 2)
            self.assertEqual(values["acquire_errors"], 1)
            self.assertAlmostEqual(values["acquire_ms"], 3)
            self.assertEqual(metrics.pool_new_connection_count, 1)
            self.assertAlmostEqual(metrics.pool_new_connection_seconds, 0.002)
            self.assertEqual(values["redis_count"], 2)
            self.assertEqual(values["redis_errors"], 1)
            self.assertEqual(values["pipeline_count"], 1)
            self.assertAlmostEqual(values["redis_ms"], 4)
            self.assertAlmostEqual(values["io_union_ms"], 10)
            self.assertEqual(values["open_spans"], 0)
            self.assertNotIn("private", performance._timing_fields("timing", values))
        finally:
            performance.reset_request_metrics(token)

    def _assert_disconnect_clips_inflight_io(self) -> None:
        now = 100.0
        entered = asyncio.Event()
        release = asyncio.Event()
        detached = None

        async def late_call():
            with performance.measure_request_dependency("redis"):
                entered.set()
                await release.wait()

        async def app(_scope, _receive, send):
            nonlocal detached, now
            detached = asyncio.create_task(late_call())
            await entered.wait()
            now += 0.006
            await send({"type": "http.response.body", "body": b"x"})

        async def send(_message):
            raise ConnectionError

        async def run():
            nonlocal now
            middleware = performance.RequestPerformanceMiddleware(app)
            scope = {
                "type": "http", "path": "/test", "method": "GET",
                "headers": [(b"x-platform-qa-phase", b"teammate_profile")],
            }
            with self.assertRaises(ConnectionError):
                await middleware(scope, None, send)
            self.assertIsNone(performance.current_request_metrics())
            now += 1
            release.set()
            await detached
            self.assertEqual(middleware._block_totals["open_spans"], 1)
            self.assertEqual(middleware._block_totals["redis_count"], 0)
            self.assertAlmostEqual(middleware._block_totals["io_union_ms"], 6)

        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance, "perf_counter", side_effect=lambda: now),
            patch.object(performance.logger, "warning") as warning,
        ):
            asyncio.run(run())
        warning.assert_called_once()
        rendered = warning.call_args.args[0] % warning.call_args.args[1:]
        self.assertIn("timing_body_count=0", rendered)
        self.assertIn("timing_open_spans=1", rendered)

    def test_ready_vote_success_is_included_when_interval_selected(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        vote_metrics = self.metrics(method="POST")
        vote_metrics.path = "/api/v1/tournaments/demo/deadlock/ready-check/vote"
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            for index in range(performance.REQUEST_PERF_SAMPLE_INTERVAL):
                metrics = vote_metrics if index == 15 else self.metrics(method="GET")
                middleware._log_if_slow(
                    {
                        "route": SimpleNamespace(
                            path="/{slug}/deadlock/ready-check/vote"
                        )
                    },
                    metrics,
                    200,
                )

        log_info.assert_called_once()
        rendered = log_info.call_args.args[0] % log_info.call_args.args[1:]
        self.assertIn("request_perf_selection=interval", rendered)
        self.assertIn("request_perf_completion_count=16", rendered)

    def test_trigger_and_interval_overlap_logs_once_with_safe_reason(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "warning") as log_warning,
        ):
            for _ in range(performance.REQUEST_PERF_SAMPLE_INTERVAL - 1):
                middleware._log_if_slow(
                    {"route": SimpleNamespace(path="/tournaments/{slug}")},
                    self.metrics(method="GET"),
                    200,
                )
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/tournaments/{slug}")},
                self.metrics(method="GET"),
                503,
            )

        log_warning.assert_called_once()
        rendered = log_warning.call_args.args[0] % log_warning.call_args.args[1:]
        self.assertIn("request_perf_selection=trigger_and_interval", rendered)
        self.assertIn("request_perf_completion_count=16", rendered)

    def test_disabled_request_perf_gate_does_not_sample_fast_requests(self) -> None:
        async def app(_scope: dict, _receive: object, send: object) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send(
                {"type": "http.response.body", "body": b"ok", "more_body": False}
            )

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_message: dict[str, object]) -> None:
            return None

        middleware = performance.RequestPerformanceMiddleware(app)
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/tournaments/demo",
            "headers": [],
            "client": None,
        }
        with (
            patch.object(performance, "get_settings", return_value=self.settings(enabled=False)),
            patch.object(performance.logger, "info") as log_info,
            patch.object(performance.logger, "warning") as log_warning,
        ):
            for _ in range(performance.REQUEST_PERF_SAMPLE_INTERVAL):
                asyncio.run(middleware(scope, receive, send))

        log_info.assert_not_called()
        log_warning.assert_not_called()
        self.assertEqual(middleware._completed_request_count, 0)

    def test_fast_failed_requests_are_always_logged_as_warnings(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        with (
            patch.object(performance, "get_settings", return_value=self.settings(log_mutations=False)),
            patch.object(performance.logger, "info") as log_info,
            patch.object(performance.logger, "warning") as log_warning,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/tournaments/{slug}")},
                self.metrics(method="GET"),
                503,
            )

        log_info.assert_not_called()
        log_warning.assert_called_once()
        with self.subTest("disconnect with an outstanding Redis call"):
            self._assert_disconnect_clips_inflight_io()

    def test_ready_vote_pool_wait_does_not_log_every_successful_vote(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        metrics = self.metrics(method="POST")
        metrics.path = "/api/v1/tournaments/demo/deadlock/ready-check/vote"
        metrics.pool_checkout_wait_seconds = 0.2
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/{slug}/deadlock/ready-check/vote")},
                metrics,
                200,
            )

        log_info.assert_not_called()

    def test_ready_vote_checkout_records_count_and_duration_separately(self) -> None:
        token = performance.start_request_metrics(
            "POST",
            "/api/v1/tournaments/demo/deadlock/ready-check/vote",
        )
        try:
            performance.record_pool_checkout_wait(0.004)
            performance.record_ready_vote_checkout(0.006)
            metrics = performance.current_request_metrics()
            self.assertIsNotNone(metrics)
            assert metrics is not None
            self.assertEqual(metrics.ready_vote_checkout_count, 1)
            self.assertEqual(metrics.ready_vote_checkout_ms, 6.0)
            self.assertEqual(metrics.pool_checkout_wait_seconds, 0.004)
        finally:
            performance.reset_request_metrics(token)

    def test_pool_hold_records_separately_from_checkout_wait(self) -> None:
        token = performance.start_request_metrics(
            "GET",
            "/api/v1/users/me",
        )
        try:
            performance.record_pool_checkout_wait(0.012)
            performance.record_pool_connection_hold(0.456)
            metrics = performance.current_request_metrics()
            self.assertIsNotNone(metrics)
            assert metrics is not None
            self.assertEqual(metrics.pool_checkout_wait_seconds, 0.012)
            self.assertEqual(metrics.pool_connection_hold_seconds, 0.456)
            self.assertEqual(metrics.pool_connection_hold_count, 1)
        finally:
            performance.reset_request_metrics(token)
        with self.subTest("overlapping acquisition, SQL and Redis timing"):
            self._assert_dependency_boundaries()

    def test_redis_read_model_event_has_low_cardinality_timing_only(self) -> None:
        token = performance.start_request_metrics("GET", "/api/v1/users/me")
        try:
            performance.record_redis_read_model_event(
                model="user_account",
                outcome="write_error",
                get_ms=1.25,
                build_ms=8.5,
                set_ms=2.75,
                include_payload_metadata=False,
            )
            performance.record_redis_read_model_event(
                model="teams",
                outcome="miss",
                get_ms=0.5,
                build_ms=4.0,
                set_ms=1.0,
                payload_bytes=32,
                revision=9,
            )
            metrics = performance.current_request_metrics()
            self.assertIsNotNone(metrics)
            assert metrics is not None
            self.assertEqual(
                metrics.redis_read_model_events,
                [
                    {
                        "model": "user_account",
                        "outcome": "write_error",
                        "get_ms": 1.25,
                        "build_ms": 8.5,
                        "set_ms": 2.75,
                    },
                    {
                        "model": "teams",
                        "outcome": "miss",
                        "get_ms": 0.5,
                        "build_ms": 4.0,
                        "set_ms": 1.0,
                        "payload_bytes": 32,
                        "revision": 9,
                    },
                ],
            )
            middleware = performance.RequestPerformanceMiddleware(app=None)
            with (
                patch.object(performance, "get_settings", return_value=self.settings()),
                patch.object(performance.logger, "info") as log_info,
            ):
                middleware._log_if_slow(
                    {"route": SimpleNamespace(path="/users/me")}, metrics, 200
                )

            log_info.assert_called_once()
            rendered = log_info.call_args.args[0] % log_info.call_args.args[1:]
            self.assertIn("redis_read_model_models=user_account", rendered)
            self.assertIn("redis_read_model_outcomes=write_error", rendered)
            self.assertIn("redis_read_model_get_ms=1.75", rendered)
            self.assertIn("redis_read_model_build_ms=12.50", rendered)
            self.assertIn("redis_read_model_set_ms=3.75", rendered)
            self.assertNotIn("user_id", rendered)
            self.assertNotIn("read-model:v1:", rendered)
        finally:
            performance.reset_request_metrics(token)

    def test_auth_bootstrap_stages_record_bounded_components(self) -> None:
        token = performance.start_request_metrics(
            "GET",
            "/api/v1/auth/bootstrap",
        )
        try:
            performance.record_auth_bootstrap_stage(
                "auth_bootstrap_auth_query",
                0.012,
            )
            performance.record_auth_bootstrap_stage(
                "auth_bootstrap_avatar_query",
                0.034,
            )
            performance.record_auth_bootstrap_stage(
                "auth_bootstrap_response_build",
                0.005,
            )
            performance.record_auth_bootstrap_stage("untrusted_stage", 99.0)
            metrics = performance.current_request_metrics()
            self.assertIsNotNone(metrics)
            assert metrics is not None
            self.assertEqual(
                metrics.auth_bootstrap_stage_seconds,
                {
                    "auth_bootstrap_auth_query": 0.012,
                    "auth_bootstrap_avatar_query": 0.034,
                    "auth_bootstrap_response_build": 0.005,
                },
            )
        finally:
            performance.reset_request_metrics(token)

    def test_pool_hold_fields_are_emitted_for_slow_reads(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        metrics = self.metrics(method="GET")
        metrics.path = "/api/v1/users/me"
        metrics.pool_checkout_wait_seconds = 0.2
        metrics.pool_connection_hold_seconds = 0.9
        metrics.pool_connection_hold_count = 1
        metrics.pool_new_connection_count = 1
        metrics.pool_new_connection_seconds = 0.125
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/users/me")},
                metrics,
                200,
            )
            rendered = log_info.call_args.args[0] % log_info.call_args.args[1:]
        self.assertIn("pool_checkout_wait_ms=200.00", rendered)
        self.assertIn("pool_connection_hold_ms=900.00", rendered)
        self.assertIn("pool_connection_hold_count=1", rendered)
        self.assertIn("pool_new_connection_count=1 pool_new_connection_ms=125.00", rendered)

    def test_auth_bootstrap_stage_fields_are_emitted(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        metrics = self.metrics(method="GET")
        metrics.path = "/api/v1/auth/bootstrap"
        metrics.auth_bootstrap_stage_seconds = {
            "auth_bootstrap_auth_query": 0.012,
            "auth_bootstrap_avatar_query": 0.034,
            "auth_bootstrap_response_build": 0.005,
        }
        metrics.sql_time_seconds = 1.0
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/auth/bootstrap")},
                metrics,
                200,
            )
            rendered = log_info.call_args.args[0] % log_info.call_args.args[1:]
        self.assertIn("auth_bootstrap_auth_query_ms=12.00", rendered)
        self.assertIn("auth_bootstrap_avatar_query_ms=34.00", rendered)
        self.assertIn("auth_bootstrap_response_build_ms=5.00", rendered)

    def test_sampled_ssr_auth_bootstrap_is_logged_when_fast(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        metrics = self.metrics(method="GET")
        metrics.path = "/api/v1/auth/bootstrap"
        with (
            patch.object(
                performance,
                "get_settings",
                return_value=self.settings(auth_bootstrap_log_enabled=True),
            ),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {
                    "headers": [(b"x-platform-ssr-trace", b"1")],
                    "route": SimpleNamespace(path="/auth/bootstrap"),
                },
                metrics,
                200,
            )

        log_info.assert_called_once()

    def test_timeout_marker_and_forged_trace_do_not_bypass_api_log_gate(self) -> None:
        async def run_request(headers: list[tuple[bytes, bytes]]) -> None:
            async def app(_scope: dict, _receive: object, send: object) -> None:
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok", "more_body": False})

            async def receive() -> dict[str, object]:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(_message: dict[str, object]) -> None:
                return None

            middleware = performance.RequestPerformanceMiddleware(app)
            scope = {
                "type": "http",
                "method": "GET",
                "path": "/api/v1/auth/bootstrap",
                "headers": headers,
                "route": SimpleNamespace(path="/auth/bootstrap"),
                "client": None,
            }
            await middleware(scope, receive, send)

        timeout_marker = (b"x-platform-timeout-diagnostic-id", b"tdiag-123-00001")
        trace_marker = (b"x-platform-ssr-trace", b"1")
        with (
            patch.object(
                performance,
                "get_settings",
                return_value=SimpleNamespace(
                    platform_perf_log_enabled=True,
                    platform_perf_log_mutations=False,
                    platform_perf_slow_request_ms=1000,
                    platform_perf_slow_db_ms=500,
                    platform_perf_sql_count_threshold=25,
                    platform_perf_auth_bootstrap_log_enabled=False,
                ),
            ),
            patch.object(performance.logger, "info") as log_info,
            patch.object(performance.logger, "warning") as log_warning,
        ):
            asyncio.run(run_request([timeout_marker, trace_marker]))
            log_info.assert_not_called()
            log_warning.assert_not_called()

        with (
            patch.object(
                performance,
                "get_settings",
                return_value=SimpleNamespace(
                    platform_perf_log_enabled=True,
                    platform_perf_log_mutations=False,
                    platform_perf_slow_request_ms=1000,
                    platform_perf_slow_db_ms=500,
                    platform_perf_sql_count_threshold=25,
                    platform_perf_auth_bootstrap_log_enabled=True,
                ),
            ),
            patch.object(performance.logger, "info") as log_info,
            patch.object(performance.logger, "warning") as log_warning,
        ):
            asyncio.run(run_request([timeout_marker]))
            log_info.assert_not_called()
            log_warning.assert_not_called()

    def test_slow_request_still_logs_without_timeout_marker_identity(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        metrics = self.metrics(method="GET")
        metrics.started_at = perf_counter() - 2.0
        metrics.path = "/api/v1/tournaments/demo/workspace"
        metrics.diagnostic_activation = "trace_absent"
        diagnostic_id = "tdiag-123-00001"
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {
                    "headers": [
                        (b"x-platform-timeout-diagnostic-id", diagnostic_id.encode("ascii")),
                    ],
                    "route": SimpleNamespace(path="/tournaments/{slug}"),
                },
                metrics,
                200,
            )

        log_info.assert_called_once()
        rendered = log_info.call_args.args[0] % log_info.call_args.args[1:]
        self.assertIn("request_perf request_id=request", rendered)
        self.assertIn("diagnostic_activation=trace_absent", rendered)
        self.assertNotIn("diagnostic_id=", rendered)
        self.assertNotIn(diagnostic_id, rendered)

    def test_sampled_ssr_identity_preserves_proxy_request_id_and_cf_ray(self) -> None:
        scope = {
            "headers": [
                (b"x-request-id", b"proxy-request"),
                (b"cf-ray", b"proxy-ray"),
                (b"x-platform-ssr-trace", b"1"),
                (b"x-platform-ssr-request-id", b"ssr-request"),
                (b"x-platform-ssr-cf-ray", b"ssr-ray"),
            ]
        }

        self.assertEqual(
            performance._request_identity_from_scope(scope),
            ("ssr-request", "ssr-ray"),
        )

    def test_diagnostic_ssr_identity_requires_matching_validated_run(self) -> None:
        scope = {
            "headers": [
                (b"x-request-id", b"proxy-request"),
                (b"cf-ray", b"proxy-ray"),
                (b"x-platform-ssr-trace", b"a" * 32),
                (b"x-platform-ssr-request-id", b"ssr-request"),
                (b"x-platform-ssr-cf-ray", b"ssr-ray"),
            ]
        }
        self.assertEqual(
            performance._request_identity_from_scope(scope),
            ("proxy-request", "proxy-ray"),
        )
        self.assertEqual(
            performance._request_identity_from_scope(
                scope, diagnostic_run_id="a" * 32
            ),
            ("ssr-request", "ssr-ray"),
        )
        self.assertEqual(
            performance._request_identity_from_scope(
                scope, diagnostic_run_id="b" * 32
            ),
            ("proxy-request", "proxy-ray"),
        )

    def test_non_sampled_identity_keeps_proxy_headers(self) -> None:
        scope = {
            "headers": [
                (b"x-request-id", b"proxy-request"),
                (b"cf-ray", b"proxy-ray"),
                (b"x-platform-ssr-request-id", b"ssr-request"),
                (b"x-platform-ssr-cf-ray", b"ssr-ray"),
            ]
        }

        self.assertEqual(
            performance._request_identity_from_scope(scope),
            ("proxy-request", "proxy-ray"),
        )

    def test_fast_auth_bootstrap_requires_the_ssr_sample_marker(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        metrics = self.metrics(method="GET")
        metrics.path = "/api/v1/auth/bootstrap"
        with (
            patch.object(
                performance,
                "get_settings",
                return_value=self.settings(auth_bootstrap_log_enabled=True),
            ),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/auth/bootstrap")},
                metrics,
                200,
            )

        log_info.assert_not_called()

    def test_workspace_stages_are_recorded_on_the_existing_request_metrics(self) -> None:
        token = performance.start_request_metrics(
            "GET",
            "/api/v1/tournaments/demo/workspace",
        )
        try:
            performance.record_workspace_stage("workspace_auth", 0.004)
            performance.record_workspace_stage("workspace_auth", 0.001)
            performance.record_workspace_stage("workspace_etag", 0.002)
            performance.record_workspace_stage("ready_vote_auth", 0.5)
            metrics = performance.current_request_metrics()
            self.assertIsNotNone(metrics)
            assert metrics is not None
            self.assertEqual(metrics.workspace_stage_seconds["workspace_auth"], 0.005)
            self.assertEqual(metrics.workspace_stage_seconds["workspace_etag"], 0.002)
            self.assertNotIn("ready_vote_auth", metrics.workspace_stage_seconds)
        finally:
            performance.reset_request_metrics(token)

    def test_workspace_log_exposes_conditional_preflight_stage(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        metrics = self.metrics(method="GET")
        metrics.path = "/api/v1/tournaments/demo/workspace"
        metrics.workspace_stage_seconds["workspace_conditional_preflight"] = 0.012
        metrics.sql_time_seconds = 1.0
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/{slug}/workspace")},
                metrics,
                304,
            )

        rendered = log_info.call_args.args[0] % log_info.call_args.args[1:]
        self.assertIn("workspace_conditional_preflight_ms=12.00", rendered)
        self.assertIn("workspace_tournament_base_ms=0.00", rendered)

    def test_ready_vote_log_format_exposes_checkout_metrics(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        metrics = self.metrics(method="POST")
        metrics.path = "/api/v1/tournaments/demo/deadlock/ready-check/vote"
        metrics.ready_vote_checkout_count = 1
        metrics.ready_vote_checkout_ms = 6.0
        metrics.ready_vote_admission_inflight = 3
        metrics.ready_vote_admission_limit = 4
        metrics.ready_vote_admission_wait_ms = 25.5
        metrics.ready_vote_admitted_total = 12
        metrics.ready_vote_shed_total = 2
        metrics.ready_vote_controller_state = "pressure"
        metrics.ready_vote_controller_limit_changes = 3
        metrics.ready_vote_cpu_pressure = 81.5
        metrics.ready_vote_pool_wait_ms = 4.0
        metrics.ready_vote_cpu_monitor_sample_ms = 0.12
        metrics.ready_vote_cpu_monitor_samples = 20
        metrics.ready_vote_admission_shed = True
        # Force the slow path to verify the emitted field names and values
        # without relying on process-global log state.
        metrics.sql_time_seconds = 1.0
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "info") as log_info,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/{slug}/deadlock/ready-check/vote")},
                metrics,
                200,
            )
            log_info.assert_called_once()
            rendered = log_info.call_args.args[0] % log_info.call_args.args[1:]
        self.assertIn("ready_vote_checkout_count=1", rendered)
        self.assertIn("ready_vote_checkout_ms=6.00", rendered)
        self.assertIn("ready_vote_admission_inflight=3", rendered)
        self.assertIn("ready_vote_admission_limit=4", rendered)
        self.assertIn("ready_vote_admission_wait_ms=25.50", rendered)
        self.assertIn("ready_vote_controller_state=pressure", rendered)
        self.assertIn("ready_vote_cpu_pressure=81.50", rendered)
        self.assertIn("ready_vote_cpu_monitor_sample_ms=0.12", rendered)
        self.assertIn("ready_vote_cpu_monitor_samples=20", rendered)
        self.assertIn("ready_vote_admission_shed=True", rendered)
        self.assertNotIn("ready_vote_counter_ms", rendered)
        with self.subTest("verbose vote carrying both timing populations"):
            middleware = performance.RequestPerformanceMiddleware(app=None)
            metrics.qa_phase = "ready_vote"
            metrics.cf_ray = "a" * 80
            metrics.client_fingerprint = "b" * 32
            metrics.path = f"/api/v1/tournaments/{'t' * 100}/deadlock/ready-check/vote"
            metrics.response_bytes = 12_345
            metrics.started_at = 10
            with (
                patch.object(performance, "get_settings", return_value=self.settings()),
                patch.object(performance, "perf_counter", return_value=15),
                patch.object(performance.logger, "info") as info,
            ):
                for _ in range(performance.REQUEST_PERF_SAMPLE_INTERVAL):
                    timing = metrics.lifecycle_timing = performance._LifecycleTiming()
                    timing.body_sent_at = 14.812
                    timing.sql.seconds = 2.013
                    timing.acquire.seconds = 1.098
                    timing.redis.seconds = 1.022
                    timing.union_seconds = 4.133
                    timing.exclusive = dict.fromkeys(
                        ("middleware", "dispatch", "auth", "orm", "commit", "close", "app", "send", "post"),
                        0.095,
                    )
                    middleware._log_if_slow(
                        {"route": SimpleNamespace(path="/{slug}/deadlock/ready-check/vote")},
                        metrics,
                        200,
                    )
            args = info.call_args.args
            record = logging.LogRecord(
                "platform.performance", logging.INFO, "", 0, args[0], args[1:], None
            )
            line = JsonUtcFormatter().format(record)
            self.assertLess(len(line.encode()), 4096)
            message = json.loads(line)["message"]
            self.assertIn("timing_io_union_ms=4133.000", message)
            self.assertIn("block_qa_count=16", message)
            self.assertIn("block_io_union_ms=66128.000", message)
            self.assertIn("request_perf_sample_interval=16", message)

    def test_ready_vote_error_log_includes_zero_checkout_metrics(self) -> None:
        middleware = performance.RequestPerformanceMiddleware(app=None)
        metrics = self.metrics(method="POST")
        metrics.path = "/api/v1/tournaments/demo/deadlock/ready-check/vote"
        with (
            patch.object(performance, "get_settings", return_value=self.settings()),
            patch.object(performance.logger, "warning") as log_warning,
        ):
            middleware._log_if_slow(
                {"route": SimpleNamespace(path="/{slug}/deadlock/ready-check/vote")},
                metrics,
                503,
            )

        log_warning.assert_called_once()
        rendered = log_warning.call_args.args[0] % log_warning.call_args.args[1:]
        self.assertIn("ready_vote_checkout_count=0", rendered)
        self.assertIn("ready_vote_checkout_ms=0.00", rendered)

    def test_qa_phase_header_is_bounded_and_namespaced(self) -> None:
        with self.subTest("exact lifecycle profile membership"):
            self._assert_tournament_profile_markers()
        self.assertEqual(
            performance.qa_phase_from_scope(
                {"headers": [(b"x-platform-qa-phase", b"write_ready_burst_5s")]}
            ),
            "write_ready_burst_5s",
        )
        self.assertIsNone(
            performance.qa_phase_from_scope(
                {"headers": [(b"x-platform-qa-phase", b"arbitrary-user-value")]}
            )
        )


if __name__ == "__main__":
    unittest.main()
