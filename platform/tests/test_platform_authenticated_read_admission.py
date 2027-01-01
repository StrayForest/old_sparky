from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, Request

from apps.platform_api.app.api.router import api_router
from apps.platform_api.app.api.routes import admin_tournament_tests
from apps.platform_api.app.api.schemas import AdminTournamentTestResponse
from apps.platform_api.app.services import roster_lock_admission
from python_packages.platform_infra import security
from python_packages.platform_infra.authenticated_read_admission import (
    AuthenticatedReadAdmission,
    _has_session_cookie,
)
from python_packages.platform_infra.config import get_settings
from python_packages.platform_infra.db import get_db_session
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase, next_test_asgi_peer


_ADMISSION_OBSERVER_TIMEOUT_SECONDS = 0.5


async def _cancel_and_reap(task: asyncio.Task[object]) -> None:
    if not task.done():
        task.cancel()
    await asyncio.wait_for(
        asyncio.gather(task, return_exceptions=True),
        timeout=_ADMISSION_OBSERVER_TIMEOUT_SECONDS,
    )


class AuthenticatedReadAdmissionTests(PlatformIsolatedAsyncioTestCase):
    async def test_saturated_read_is_shed_before_database_work(self) -> None:
        controller = AuthenticatedReadAdmission(
            limit=1,
            max_waiters=0,
            wait_timeout_ms=0,
        )
        admitted, _wait, snapshot = await controller.acquire()
        self.assertTrue(admitted)
        self.assertEqual(snapshot.inflight, 1)

        shed, wait, snapshot = await controller.acquire()

        self.assertFalse(shed)
        self.assertLess(wait, 0.01)
        self.assertEqual(snapshot.waiters, 0)
        self.assertEqual(snapshot.shed_total, 1)
        await controller.release()
        self.assertEqual(controller.snapshot().inflight, 0)

    async def test_waiter_budget_is_bounded(self) -> None:
        controller = AuthenticatedReadAdmission(
            limit=1,
            max_waiters=1,
            wait_timeout_ms=100,
        )
        admitted, _wait, _snapshot = await controller.acquire()
        self.assertTrue(admitted)

        wait_started = asyncio.Event()
        original_wait = controller._condition.wait

        async def observed_wait() -> None:
            wait_started.set()
            await original_wait()

        waiter: asyncio.Task | None = None
        try:
            with patch.object(
                controller._condition,
                "wait",
                side_effect=observed_wait,
            ):
                waiter = asyncio.create_task(controller.acquire())
                await asyncio.wait_for(
                    wait_started.wait(),
                    timeout=_ADMISSION_OBSERVER_TIMEOUT_SECONDS,
                )
                self.assertEqual(controller.snapshot().waiters, 1)
                shed, _wait, snapshot = await controller.acquire()
                self.assertFalse(shed)
                self.assertEqual(snapshot.shed_total, 1)

                await controller.release()
                waiter_admitted, _wait, _snapshot = await asyncio.wait_for(
                    asyncio.shield(waiter),
                    timeout=_ADMISSION_OBSERVER_TIMEOUT_SECONDS,
                )
                self.assertTrue(waiter_admitted)
                await controller.release()
        finally:
            if waiter is not None:
                await _cancel_and_reap(waiter)
            for _ in range(2):
                if controller.snapshot().inflight <= 0:
                    break
                await controller.release()
            self.assertEqual(controller.snapshot().inflight, 0)
            self.assertEqual(controller.snapshot().waiters, 0)

    def test_cookie_match_requires_the_configured_session_name(self) -> None:
        scope = {
            "headers": [
                (b"cookie", b"theme=dark; deadlock_platform_session=token"),
            ]
        }
        self.assertTrue(_has_session_cookie(scope, "deadlock_platform_session"))
        self.assertFalse(_has_session_cookie(scope, "other_session"))


class RosterLockAdmissionTests(PlatformIsolatedAsyncioTestCase):
    LOCK = "/tournaments/sample/deadlock/auto-assignment/run/lock"
    GENERATE = "/admin/tournament-tests/sample/teams/generate"

    async def asyncSetUp(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.checkouts = []
        self.auth_queries = []
        self.roles = {"admin"}
        self.started = {name: asyncio.Event() for name in ("lock", "generate")}
        self.release = {name: asyncio.Event() for name in self.started}
        self.enterContext(patch.object(security, "remember_authenticated_session"))

        async def checkout(request: Request):
            name = request.query_params.get("name")
            self.checkouts.append(name)

            async def authenticate(*_args):
                self.auth_queries.append(name)
                session = SimpleNamespace(last_seen_at=datetime.now(UTC))
                user = SimpleNamespace(id="actor", status="active")
                rows = [(session, user, role) for role in self.roles or {None}]
                return SimpleNamespace(all=lambda: rows)

            async def first_lookup(_statement):
                if name in self.started:
                    self.started[name].set()
                    await self.release[name].wait()
                return None

            return SimpleNamespace(
                execute=authenticate,
                scalar=first_lookup,
                scalars=AsyncMock(return_value=SimpleNamespace(all=list)),
            )

        self.app = FastAPI()
        self.app.include_router(api_router)
        self.app.dependency_overrides[get_db_session] = checkout
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=next_test_asgi_peer()),
            base_url="https://test.local",
            headers={"Cookie": f"{get_settings().platform_session_cookie_name}=sample"},
        ))

    def _start(self, path: str, name: str) -> asyncio.Task:
        task = asyncio.create_task(self.client.post(path, params={"name": name}))
        self.addAsyncCleanup(_cancel_and_reap, task)
        return task

    async def _saturate(self) -> tuple[asyncio.Task, asyncio.Task]:
        lock = self._start(self.LOCK, "lock")
        generate = self._start(self.GENERATE, "generate")
        for event in self.started.values():
            await asyncio.wait_for(event.wait(), timeout=_ADMISSION_OBSERVER_TIMEOUT_SECONDS)
        return lock, generate

    def _observe_queued_requests(self) -> asyncio.Queue[None]:
        slots = roster_lock_admission._admissions[self.loop].slots
        acquire = slots.acquire
        queued: asyncio.Queue[None] = asyncio.Queue()

        async def observed_acquire() -> bool:
            # The saturated semaphore queues this request before yielding.
            queued.put_nowait(None)
            return await acquire()

        self.enterContext(patch.object(slots, "acquire", new=observed_acquire))
        return queued

    def _assert_busy(self, response: httpx.Response) -> None:
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Retry-After"], "1")
        self.assertEqual(response.json(), {
            "detail": "The platform is temporarily busy. Retry the request shortly."
        })

    async def test_shared_fifo_precedes_checkout_and_rechecks_roles_while_reads_continue(self) -> None:
        lock, generate = await self._saturate()
        observed = self._observe_queued_requests()
        queued = [self._start(self.GENERATE, str(index)) for index in range(20)]
        async with asyncio.timeout(_ADMISSION_OBSERVER_TIMEOUT_SECONDS):
            for _ in queued:
                await observed.get()
        async with asyncio.timeout(_ADMISSION_OBSERVER_TIMEOUT_SECONDS):
            self._assert_busy(await self.client.post(self.LOCK))
            anonymous = await self.client.post(self.LOCK, headers={"Cookie": "other=sample"})
            self.assertEqual(anonymous.status_code, 401)
            self.assertEqual(anonymous.json(), {"detail": "Authentication required."})
            read = await self.client.get("/admin/tournament-tests?name=read")
            self.assertEqual(read.status_code, 200)
        self.assertEqual(self.checkouts, ["lock", "generate", "read"])
        self.assertEqual(self.auth_queries, self.checkouts)

        self.roles.clear()
        self.release["lock"].set()
        async with asyncio.timeout(2):
            self.assertEqual((await lock).status_code, 404)
            for task in queued:
                self.assertEqual((await task).status_code, 403)
        self.assertEqual(self.checkouts[3:], [str(i) for i in range(20)])
        self.assertEqual(self.auth_queries, self.checkouts)
        self.assertFalse(generate.done())
        self.release["generate"].set()
        self.assertEqual((await generate).status_code, 404)
        self.assertNotIn(self.loop, roster_lock_admission._admissions)

    async def test_timeout_cancellation_and_disconnect_leave_no_pending_write(self) -> None:
        lock, generate = await self._saturate()
        with patch.object(roster_lock_admission, "_WAIT_SECONDS", 0.01):
            self._assert_busy(await self.client.post(self.GENERATE))
        observed = self._observe_queued_requests()
        cancelled = self._start(self.LOCK, "cancel")
        await asyncio.wait_for(observed.get(), _ADMISSION_OBSERVER_TIMEOUT_SECONDS)
        disconnected = self._start(self.GENERATE, "gone")
        await asyncio.wait_for(observed.get(), _ADMISSION_OBSERVER_TIMEOUT_SECONDS)
        await _cancel_and_reap(cancelled)
        self.assertTrue(cancelled.cancelled())
        with patch.object(Request, "is_disconnected", return_value=True):
            await _cancel_and_reap(lock)
            self._assert_busy(await asyncio.wait_for(disconnected, _ADMISSION_OBSERVER_TIMEOUT_SECONDS))
        self.assertEqual(self.checkouts, ["lock", "generate"])
        self.assertEqual(self.auth_queries, self.checkouts)
        await _cancel_and_reap(generate)
        self.assertNotIn(self.loop, roster_lock_admission._admissions)
        self.assertEqual((await self.client.post(self.LOCK)).status_code, 404)

    async def test_success_releases_before_asgi_response_send(self) -> None:
        summary = AdminTournamentTestResponse(
            id="sample", slug="sample", name="Sample", visibility="public",
            status="active", stage="teams_locked", join_code="test", counts={}, capabilities={},
        )
        fixture = SimpleNamespace(tournament_id=summary.id)
        tournament = SimpleNamespace(id=summary.id, admin_test_fixture=True)
        teams = [{"name": "Sample team"}]
        run = SimpleNamespace(id="run", result_snapshot={"teams": teams})
        close_observed = asyncio.Event()

        async def close():
            self.assertIn(self.loop, roster_lock_admission._admissions)
            # The replay must already have materialized the response.
            del run.id, run.result_snapshot
            close_observed.set()

        db = SimpleNamespace(
            scalar=AsyncMock(side_effect=[fixture, tournament, fixture, run]),
            close=AsyncMock(side_effect=close),
            commit=AsyncMock(),
        )
        self.app.dependency_overrides[get_db_session] = lambda: db
        self.app.dependency_overrides[security.get_authenticated_session] = lambda: SimpleNamespace(role_slugs={"admin"})
        started = asyncio.Event()
        resume = asyncio.Event()
        with patch.object(admin_tournament_tests, "summarize_admin_tournament_test", return_value=summary):
            async def check_send(scope, receive, send):
                async def observe(message):
                    self.assertTrue(close_observed.is_set(), "ASGI response sent before DB close")
                    self.assertNotIn(self.loop, roster_lock_admission._admissions)
                    if message["type"] == "http.response.start":
                        started.set()
                        await resume.wait()
                    await send(message)

                await self.app(scope, receive, observe)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=check_send, client=next_test_asgi_peer()),
                base_url=self.client.base_url, headers=self.client.headers,
            ) as client:
                pending = asyncio.create_task(client.post(self.GENERATE))

                async def wait_for_event(event: asyncio.Event, label: str, *, timeout: float | None = None) -> None:
                    observer = asyncio.create_task(event.wait())
                    try:
                        completed, _ = await asyncio.wait(
                            (observer, pending), timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
                        )
                        if pending in completed:
                            early_response = pending.result()
                            self.fail(f"Request completed before {label}: {early_response.status_code}")
                        self.assertIn(observer, completed, f"{label} was not reached")
                    finally:
                        await _cancel_and_reap(observer)

                try:
                    async with asyncio.timeout(2):
                        await wait_for_event(close_observed, "DB close")
                        await wait_for_event(started, "ASGI response start", timeout=_ADMISSION_OBSERVER_TIMEOUT_SECONDS)
                        self.assertFalse(pending.done())
                        db.close.assert_awaited_once()
                        db.commit.assert_not_awaited()
                        resume.set()
                        response = await asyncio.wait_for(pending, _ADMISSION_OBSERVER_TIMEOUT_SECONDS)
                finally:
                    await _cancel_and_reap(pending)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["assignment_run_id"], "run")
                self.assertEqual(response.json()["teams"], teams)
