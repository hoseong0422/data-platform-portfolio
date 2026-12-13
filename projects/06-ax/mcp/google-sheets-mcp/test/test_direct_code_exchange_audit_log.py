import unittest
from unittest.mock import AsyncMock, patch

from auth import MemoryTokenStore, OAuthHandler


class DirectCodeExchangeAuditLogTest(unittest.IsolatedAsyncioTestCase):
    async def test_code_not_found_logs_warning_before_direct_exchange(self):
        """우리 code store에 없는 code는 PKCE 미검증 direct exchange로 빠지는데,
        이 경로가 실제로 호출되면 감사 경고 로그가 먼저 남아야 한다(재발 시 즉시 감지 목적).
        """
        store = MemoryTokenStore()
        handler = OAuthHandler(store)

        with patch.object(
            handler, "_exchange_google_code_direct", new=AsyncMock(return_value="sentinel")
        ) as mocked:
            with self.assertLogs("auth", level="WARNING") as logs:
                result = await handler._handle_code_exchange({
                    "grant_type": "authorization_code",
                    "code": "not-in-store",
                    "code_verifier": "secret-verifier-abc123",
                })

        self.assertEqual(result, "sentinel")
        mocked.assert_awaited_once_with("not-in-store", "secret-verifier-abc123")
        self.assertTrue(
            any("direct_google_code_exchange_attempted" in message for message in logs.output)
        )
        # 비밀값(code/verifier 원문)은 로그에 남기지 않는다 — code_verifier_present
        # 같은 boolean 플래그 필드명은 허용하되, 실제 원문 값은 남으면 안 된다.
        self.assertFalse(any("not-in-store" in message for message in logs.output))
        self.assertFalse(any("secret-verifier-abc123" in message for message in logs.output))


if __name__ == "__main__":
    unittest.main()
