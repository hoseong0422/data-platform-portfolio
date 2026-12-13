import json
import unittest

from auth import MemoryTokenStore, OAuthHandler, settings
from unittest.mock import patch


CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"


class FakeRequest:
    def __init__(self, *, body=None, query_params=None):
        self._body = body or {}
        self.query_params = query_params or {}

    async def json(self):
        return self._body


class OAuthClientValidationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.callback_patch = patch.object(settings, "oauth_redirect_uri", "https://mcp.example.com/oauth/callback")
        self.callback_patch.start()
        self.addCleanup(self.callback_patch.stop)
        self.store = MemoryTokenStore()
        self.handler = OAuthHandler(self.store)

    async def _register_claude(self) -> str:
        response = await self.handler.handle_register(FakeRequest(body={
            "redirect_uris": [CLAUDE_CALLBACK],
            "client_name": "Claude",
        }))
        self.assertEqual(response.status_code, 201)
        return json.loads(response.body)["client_id"]

    async def test_register_rejects_non_claude_redirect_uri(self):
        response = await self.handler.handle_register(FakeRequest(body={
            "redirect_uris": ["https://attacker.example/callback"],
        }))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.body)["error"], "invalid_redirect_uri")

    async def test_authorize_rejects_unknown_client_id(self):
        response = await self.handler.handle_authorize(FakeRequest(query_params={
            "client_id": "unknown",
            "redirect_uri": CLAUDE_CALLBACK,
        }))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.body)["error"], "unauthorized_client")

    async def test_authorize_rejects_redirect_uri_mismatch(self):
        client_id = await self._register_claude()

        response = await self.handler.handle_authorize(FakeRequest(query_params={
            "client_id": client_id,
            "redirect_uri": "https://attacker.example/callback",
        }))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.body)["error"], "invalid_request")

    async def test_authorize_accepts_registered_claude_callback(self):
        client_id = await self._register_claude()

        response = await self.handler.handle_authorize(FakeRequest(query_params={
            "client_id": client_id,
            "redirect_uri": CLAUDE_CALLBACK,
            "state": "client-state",
            "code_challenge": "challenge",
            "code_challenge_method": "S256",
        }))

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["location"].startswith(
            "https://accounts.google.com/o/oauth2/v2/auth?"
        ))

    async def test_authorize_rejects_missing_code_challenge(self):
        client_id = await self._register_claude()

        response = await self.handler.handle_authorize(FakeRequest(query_params={
            "client_id": client_id,
            "redirect_uri": CLAUDE_CALLBACK,
            "state": "client-state",
            "code_challenge": "",
            "code_challenge_method": "S256",
        }))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.body)["error"], "invalid_request")

    async def test_authorize_rejects_omitted_code_challenge_method(self):
        # RFC 7636상 code_challenge_method 생략은 "plain"을 의미하므로, 이 서버가
        # S256만 지원한다고 광고하는 이상 생략을 S256으로 잘못 수용해선 안 된다.
        client_id = await self._register_claude()

        response = await self.handler.handle_authorize(FakeRequest(query_params={
            "client_id": client_id,
            "redirect_uri": CLAUDE_CALLBACK,
            "state": "client-state",
            "code_challenge": "challenge",
            # code_challenge_method 키 자체를 보내지 않음
        }))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.body)["error"], "invalid_request")

    async def test_authorize_rejects_non_s256_code_challenge_method(self):
        client_id = await self._register_claude()

        response = await self.handler.handle_authorize(FakeRequest(query_params={
            "client_id": client_id,
            "redirect_uri": CLAUDE_CALLBACK,
            "state": "client-state",
            "code_challenge": "challenge",
            "code_challenge_method": "plain",
        }))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.body)["error"], "invalid_request")


if __name__ == "__main__":
    unittest.main()
