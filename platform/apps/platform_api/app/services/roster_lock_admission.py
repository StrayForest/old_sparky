from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from fastapi import HTTPException, Request, status

from python_packages.platform_infra.config import get_settings


_ACTIVE_LIMIT = 2
_WAITER_LIMIT = 20
_WAIT_SECONDS = 10


class _Admission:
    def __init__(self) -> None:
        self.slots = asyncio.BoundedSemaphore(_ACTIVE_LIMIT)
        self.outstanding = 0


_admissions: dict[asyncio.AbstractEventLoop, _Admission] = {}


def _busy() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="The platform is temporarily busy. Retry the request shortly.",
        headers={"Retry-After": "1"},
    )


async def admit_roster_lock(request: Request) -> AsyncIterator[None]:
    """Bound both roster writers before session checkout on this API loop."""
    if not request.cookies.get(get_settings().platform_session_cookie_name):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")

    loop = asyncio.get_running_loop()
    admission = _admissions.get(loop)
    if admission is None:
        admission = _admissions[loop] = _Admission()
    # Count the FIFO semaphore's active and queued requests, including handoffs.
    # No await separates the capacity check from reservation on this loop.
    if admission.outstanding >= _ACTIVE_LIMIT + _WAITER_LIMIT:
        raise _busy()
    admission.outstanding += 1
    try:
        deadline = loop.time() + _WAIT_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                await admission.slots.acquire()
        except TimeoutError:
            raise _busy() from None
        try:
            # Both routes are bodyless. Never wait for an upload or start a
            # queued mutation after observing that its caller has gone away.
            if loop.time() >= deadline or await request.is_disconnected():
                raise _busy()
            yield
        finally:
            admission.slots.release()
    finally:
        admission.outstanding -= 1
        if not admission.outstanding:
            del _admissions[loop]
