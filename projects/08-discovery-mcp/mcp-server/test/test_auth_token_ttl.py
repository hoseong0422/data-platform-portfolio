import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from auth import MemoryTokenStore, OAuthHandler, RedisTokenStore, settings
from config import Settings


class TokenTTLTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_store_expires_values_and_cleans_find_keys(self) -> None:
        store = MemoryTokenStore()
        with patch("auth.time.monotonic", return_value=100.0):
            await store.save("access:expired", {"user_email": "expired@example.com"}, ttl=10)
            await store.save("access:active", {"user_email": "active@example.com"}, ttl=20)

        with patch("auth.time.monotonic", return_value=110.0):
            self.assertIsNone(await store.get("access:expired"))
            self.assertEqual(await store.find_keys("access:"), ["access:active"])

    async def test_memory_pop_consumes_value_once(self) -> None:
        store = MemoryTokenStore()
        await store.save("code:once", {"value": 1}, ttl=10)

        self.assertEqual(await store.pop("code:once"), {"value": 1})
        self.assertIsNone(await store.pop("code:once"))

    async def test_redis_pop_uses_atomic_getdel(self) -> None:
        with patch("auth.aioredis.from_url") as from_url:
            from_url.return_value.getdel = AsyncMock(return_value='{"value": 1}')
            store = RedisTokenStore("redis://example", "mcp:discovery:")

            self.assertEqual(await store.pop("code:once"), {"value": 1})

        from_url.return_value.getdel.assert_awaited_once_with(
            "mcp:discovery:code:once"
        )

    async def test_issued_and_refreshed_access_tokens_use_configured_ttl(self) -> None:
        store = MemoryTokenStore()
        handler = OAuthHandler(store)
        with (
            patch("auth.time.monotonic", return_value=100.0),
            patch.object(settings, "access_token_ttl_seconds", 123),
            patch.object(settings, "refresh_token_ttl_seconds", 456),
        ):
            issued = json.loads((await handler._issue_tokens("user@example.com")).body)

        self.assertEqual(issued["expires_in"], 123)
        self.assertEqual(store._store[f"access:{issued['access_token']}"][1], 223.0)
        self.assertEqual(store._store[f"refresh:{issued['refresh_token']}"][1], 556.0)

        with (
            patch("auth.time.monotonic", return_value=200.0),
            patch.object(settings, "access_token_ttl_seconds", 123),
        ):
            refreshed = json.loads((await handler._handle_refresh({"refresh_token": issued["refresh_token"]})).body)

        self.assertEqual(refreshed["expires_in"], 123)
        self.assertEqual(store._store[f"access:{refreshed['access_token']}"][1], 323.0)

    def test_ttls_can_be_configured_from_environment(self) -> None:
        with patch.dict(os.environ, {"ACCESS_TOKEN_TTL_SECONDS": "123", "REFRESH_TOKEN_TTL_SECONDS": "456"}, clear=True):
            configured = Settings(_env_file=None)
        self.assertEqual(configured.access_token_ttl_seconds, 123)
        self.assertEqual(configured.refresh_token_ttl_seconds, 456)


if __name__ == "__main__":
    unittest.main()
