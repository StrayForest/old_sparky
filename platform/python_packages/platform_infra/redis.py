from __future__ import annotations

import asyncio
from typing import Any

from redis.asyncio import Redis
from redis.asyncio.client import Pipeline

from python_packages.platform_infra.config import get_settings
from python_packages.platform_infra.performance import measure_request_dependency


class _RequestPipeline(Pipeline):
    async def execute(self, raise_on_error: bool = True) -> list[Any]:
        # Queueing individual commands is local. Time one awaited batch.
        with measure_request_dependency("pipeline"):
            return await super().execute(raise_on_error=raise_on_error)


class _RequestRedis(Redis):
    async def execute_command(self, *args: Any, **options: Any) -> Any:
        with measure_request_dependency("redis"):
            return await super().execute_command(*args, **options)

    def pipeline(self, transaction: bool = True, shard_hint: str | None = None) -> Pipeline:
        return _RequestPipeline(
            self.connection_pool, self.response_callbacks, transaction, shard_hint
        )


from_url = _RequestRedis.from_url
_shared_clients: dict[bool, tuple[asyncio.AbstractEventLoop, Redis]] = {}


def redis_client(
    *,
    decode_responses: bool = True,
    shared: bool = False,
) -> Redis:
    """Return an owned client or a process-local pooled client."""

    if not shared:
        return from_url(
            get_settings().platform_redis_url,
            decode_responses=decode_responses,
        )

    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError as exc:
        raise RuntimeError(
            "Shared Redis clients require a running event loop."
        ) from exc
    entry = _shared_clients.get(decode_responses)
    if entry is not None and entry[0] is current_loop:
        return entry[1]

    if entry is not None:
        raise RuntimeError(
            "Shared Redis client belongs to another event loop; "
            "dispose it on its owning loop before creating a replacement."
        )

    client = from_url(
        get_settings().platform_redis_url,
        decode_responses=decode_responses,
        max_connections=get_settings().platform_redis_max_connections,
    )
    _shared_clients[decode_responses] = (current_loop, client)
    return client


async def warm_up_redis() -> None:
    for decode_responses in (True, False):
        client = redis_client(
            decode_responses=decode_responses,
            shared=True,
        )
        await client.ping()


async def dispose_redis_clients() -> None:
    """Close process-local Redis pools during application shutdown."""

    current_loop = asyncio.get_running_loop()
    if any(loop is not current_loop for loop, _client in _shared_clients.values()):
        raise RuntimeError(
            "Shared Redis clients must be disposed on their owning event loop."
        )
    clients = tuple(client for _loop, client in _shared_clients.values())
    _shared_clients.clear()
    for client in clients:
        await client.aclose()
