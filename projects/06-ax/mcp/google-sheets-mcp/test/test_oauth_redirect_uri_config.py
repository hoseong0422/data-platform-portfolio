import unittest

from config import Settings


class OAuthRedirectUriConfigTest(unittest.TestCase):
    def test_production_without_override_fails_fast(self):
        settings = Settings(env="production", oauth_redirect_uri="")

        with self.assertRaises(RuntimeError):
            settings.get_oauth_redirect_uri()

    def test_production_with_explicit_override_is_used_as_is(self):
        settings = Settings(
            env="production",
            oauth_redirect_uri="https://google-sheets-mcp.ax.example.com/oauth/callback",
        )

        self.assertEqual(
            settings.get_oauth_redirect_uri(),
            "https://google-sheets-mcp.ax.example.com/oauth/callback",
        )

    def test_local_without_override_falls_back_to_localhost(self):
        settings = Settings(env="local", oauth_redirect_uri="", port=9090)

        self.assertEqual(
            settings.get_oauth_redirect_uri(),
            "http://localhost:9090/oauth/callback",
        )


if __name__ == "__main__":
    unittest.main()
