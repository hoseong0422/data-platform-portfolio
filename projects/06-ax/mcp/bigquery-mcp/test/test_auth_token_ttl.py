import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from auth import (
    MemoryTokenStore,
    OAuthHandler,
    RedisTokenStore,
    settings,
)
from config import Settings


class MemoryTokenStoreTTLTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_value_is_not_returned(self) -> None:
        store = MemoryTokenStore()

        with patch("auth.time.monotonic", return_value=100.0):
            await store.save("access:token", {"user_email": "user@example.com"}, ttl=10)

        with patch("auth.time.monotonic", return_value=109.9):
            self.assertIsNotNone(await store.get("access:token"))
        with patch("auth.time.monotonic", return_value=110.0):
            self.assertIsNone(await store.get("access:token"))

    async def test_find_keys_removes_expired_values_without_mutating_during_iteration(self) -> None:
        store = MemoryTokenStore()

        with patch("auth.time.monotonic", return_value=100.0):
            await store.save("access:expired", {"user_email": "expired@example.com"}, ttl=10)
            await store.save("access:active", {"user_email": "active@example.com"}, ttl=20)

        with patch("auth.time.monotonic", return_value=110.0):
            self.assertEqual(await store.find_keys("access:"), ["access:active"])

    async def test_memory_pop_consumes_value_once(self) -> None:
        store = MemoryTokenStore()
        await store.save("code:once", {"value": 1}, ttl=10)

        self.assertEqual(await store.pop("code:once"), {"value": 1})
        self.assertIsNone(await store.pop("code:once"))

    async def test_redis_pop_uses_atomic_getdel(self) -> None:
        with patch("auth.aioredis.from_url") as from_url:
            from_url.return_value.getdel = AsyncMock(return_value='{"value": 1}')
            store = RedisTokenStore("redis://example", "mcp:bigquery:")

            self.assertEqual(await store.pop("code:once"), {"value": 1})

        from_url.return_value.getdel.assert_awaited_once_with("mcp:bigquery:code:once")

    async def test_issued_tokens_have_configured_ttls(self) -> None:
        store = MemoryTokenStore()
        handler = OAuthHandler(store)

        with (
            patch("auth.time.monotonic", return_value=100.0),
            patch.object(settings, "access_token_ttl_seconds", 123),
            patch.object(settings, "refresh_token_ttl_seconds", 456),
        ):
            response = await handler._issue_tokens("user@example.com")

        payload = json.loads(response.body)
        self.assertEqual(payload["expires_in"], 123)
        self.assertEqual(
            store._store[f"access:{payload['access_token']}"][1],
            223.0,
        )
        self.assertEqual(
            store._store[f"refresh:{payload['refresh_token']}"][1],
            100.0 + 456,
        )

    async def test_refresh_issues_a_new_one_hour_access_token(self) -> None:
        store = MemoryTokenStore()
        handler = OAuthHandler(store)
        await store.save("refresh:refresh-token", {"user_email": "user@example.com"}, ttl=456)

        with (
            patch("auth.time.monotonic", return_value=200.0),
            patch.object(settings, "access_token_ttl_seconds", 123),
        ):
            response = await handler._handle_refresh({"refresh_token": "refresh-token"})

        payload = json.loads(response.body)
        self.assertEqual(payload["expires_in"], 123)
        self.assertEqual(
            store._store[f"access:{payload['access_token']}"][1],
            323.0,
        )

    def test_ttls_can_be_configured_from_environment(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ACCESS_TOKEN_TTL_SECONDS": "123",
                "REFRESH_TOKEN_TTL_SECONDS": "456",
            },
            clear=True,
        ):
            configured = Settings(_env_file=None)

        self.assertEqual(configured.access_token_ttl_seconds, 123)
        self.assertEqual(configured.refresh_token_ttl_seconds, 456)


if __name__ == "__main__":
    unittest.main()
