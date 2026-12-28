from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from redis.exceptions import ConnectionError as RedisConnectionError

from apps.platform_api.app.services import tournament_catalog_cache as catalog_cache
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.ttl: dict[str, int] = {}

    async def get(self, key: str) -> bytes | None:
        return self.store.get(key)

    async def set(self, key: str, value: bytes, *, ex: int, nx: bool) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        self.ttl[key] = ex
        return True

    async def eval(
        self, script: str, count: int, key: str, expected: bytes, *args
    ) -> int:
        if self.store.get(key) != expected:
            return 0
        if args:
            self.store[key], self.ttl[key] = args
        else:
            del self.store[key], self.ttl[key]
        return 1


class TournamentCatalogCacheTests(PlatformIsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = _FakeRedis()
        self.enterContext(patch.object(catalog_cache, "_cache_enabled", return_value=True))
        self.redis = self.enterContext(
            patch.object(catalog_cache, "redis_client", return_value=self.client)
        )
        self.page = catalog_cache.PublicTournamentListCacheEntry(
            body=b'[{"id":"tournament-1"}]', limit=9, has_more=True, next_cursor="cursor-1"
        )
        self.build = AsyncMock(return_value=self.page)

    @staticmethod
    def _key(**overrides: object) -> str:
        values: dict[str, object] = {
            "search": "Night Cup",
            "rank": ["Oracle", "Phantom"],
            "open_registration": False,
            "status_filter": None,
            "participants_sort": None,
            "date_sort": None,
            "limit": 9,
            "cursor": None,
        }
        values.update(overrides)
        return catalog_cache.public_tournament_list_cache_key(**values)

    async def test_key_normalizes_equivalent_public_queries(self) -> None:
        self.assertEqual(
            self._key(search=" Night Cup ", rank=["Phantom", "Oracle"]),
            self._key(search="night cup", rank=["oracle", "phantom"]),
        )
        for field, value in (
            ("search", "Day Cup"),
            ("rank", ["Oracle"]),
            ("open_registration", True),
            ("status_filter", "completed"),
            ("participants_sort", "asc"),
            ("date_sort", "nearest"),
            ("limit", 10),
            ("cursor", "cursor-1"),
        ):
            with self.subTest(field=field):
                self.assertNotEqual(self._key(**{field: value}), self._key())

    async def test_write_then_read_round_trip_uses_compact_envelope(self) -> None:
        for _ in range(2):
            entry = await catalog_cache.get_or_build_public_tournament_list(self._key(), self.build)
            self.assertEqual(entry, self.page)
        self.build.assert_awaited_once()
        self.redis.assert_called_with(decode_responses=False, shared=True)
        self.assertEqual(self.client.ttl[self._key()], 5)
        envelope = json.loads(self.client.store[self._key()])
        self.assertEqual(envelope["v"], 1)
        self.assertEqual(envelope["items"], [{"id": "tournament-1"}])
        self.assertEqual(envelope["limit"], 9)

    async def test_redis_outage_is_a_cache_miss_and_does_not_fail_the_read(self) -> None:
        for operation in ("get", "set", "eval"):
            with (
                self.subTest(operation=operation),
                patch.object(self.client, operation, side_effect=RedisConnectionError()),
            ):
                self.build.reset_mock()
                entry = await catalog_cache.get_or_build_public_tournament_list(
                    self._key(), self.build
                )
                self.assertEqual(entry, self.page)
                self.build.assert_awaited_once()

    async def test_cache_disabled_skips_all_redis_operations(self) -> None:
        with patch.object(catalog_cache, "_cache_enabled", return_value=False):
            await catalog_cache.get_or_build_public_tournament_list(self._key(), self.build)
        self.build.assert_awaited_once()
        self.redis.assert_not_called()

    async def test_malformed_cached_entry_is_a_miss(self) -> None:
        key = self._key()
        self.client.store[key] = (
            b'{"v":1,"items":{"unexpected":"shape"},"limit":9,'
            b'"has_more":false,"next_cursor":null}'
        )
        await catalog_cache.get_or_build_public_tournament_list(key, self.build)
        self.build.assert_awaited_once()
        self.assertEqual(catalog_cache._decode_entry(self.client.store[key]), self.page)

    async def test_lease_expiry_or_invalidation_fences_late_publication_and_cleanup(self) -> None:
        key = self._key()
        stale = catalog_cache.PublicTournamentListCacheEntry(b"[]", 9, False, None)

        async def late_builder():
            del self.client.store[key]
            await catalog_cache.get_or_build_public_tournament_list(key, self.build)
            return stale

        result = await catalog_cache.get_or_build_public_tournament_list(key, late_builder)
        self.assertEqual(result, stale)
        self.assertEqual(catalog_cache._decode_entry(self.client.store[key]), self.page)

        async def failing_builder():
            self.client.store[key] = b"filling:next-owner"
            raise TimeoutError("database timeout")

        del self.client.store[key]
        with self.assertRaisesRegex(TimeoutError, "database timeout"):
            await catalog_cache.get_or_build_public_tournament_list(key, failing_builder)
        self.assertEqual(self.client.store[key], b"filling:next-owner")

    async def test_cancelled_builder_yields_to_another_reader(self) -> None:
        key = self._key()
        entered = asyncio.Event()

        async def cancelled_builder():
            entered.set()
            await asyncio.Event().wait()

        async with asyncio.timeout(2):
            first = asyncio.create_task(
                catalog_cache.get_or_build_public_tournament_list(key, cancelled_builder)
            )
            await entered.wait()
            self.assertEqual(self.client.ttl[key], 2)
            self.assertIsNone(catalog_cache._decode_entry(self.client.store[key]))
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertNotIn(key, self.client.store)
            await catalog_cache.get_or_build_public_tournament_list(key, self.build)
            self.build.assert_awaited_once()

    async def test_bounded_wait_falls_back_without_replacing_active_owner(self) -> None:
        key = self._key()
        self.client.store[key] = b"filling:active"
        with patch.object(catalog_cache, "_LOOKUP_TIMEOUT_SECONDS", 0.001):
            result = await catalog_cache.get_or_build_public_tournament_list(key, self.build)
        self.assertEqual(result, self.page)
        self.build.assert_awaited_once()
        self.assertEqual(self.client.store[key], b"filling:active")


if __name__ == "__main__":
    unittest.main()
