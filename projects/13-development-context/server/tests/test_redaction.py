"""redaction 규칙 회귀 테스트.

design.md D-11 / 교차 리뷰 #4. 저장과 모든 외부 송신(Anthropic·Slack)이 통과하는 단일 관문이라
규칙이 조용히 약해지면 여러 경로에서 동시에 secret 이 새어 나간다.
"""

from __future__ import annotations

import pytest

from contexthub.redaction import redact, redact_text

SECRETS = [
    ("AKIAIOSFODNN7EXAMPLE", "[REDACTED:aws-access-key]"),
    ("ghp_" + "a" * 30, "[REDACTED:github-token]"),
    ("github_pat_" + "A1b2_" * 10, "[REDACTED:github-token]"),
    ("xapp-1-A0123456789-1234567890123-" + "ab" * 20, "[REDACTED:slack-token]"),
    ("sk-ant-api03-" + "Z" * 40, "[REDACTED:api-key]"),
    ("xoxb-1234567890-abcdefghij", "[REDACTED:slack-token]"),
    ("sk-" + "A" * 32, "[REDACTED:api-key]"),
    ("ya29." + "b" * 40, "[REDACTED:google-oauth-token]"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1g", "[REDACTED:jwt]"),
    ("f" * 45, "[REDACTED:hex-secret]"),
]


@pytest.mark.parametrize("raw,marker", SECRETS)
def test_known_secret_shapes_are_masked(raw: str, marker: str) -> None:
    out = redact_text(f"config 에 {raw} 가 박혀 있었다")
    assert raw not in out
    assert marker in out


def test_key_value_pairs_are_masked() -> None:
    out = redact_text('password = "hunter2222"\nAPI_KEY: abcd1234efgh')
    assert "hunter2222" not in out
    assert "abcd1234efgh" not in out
    # 키 이름 자체는 남아야 진단이 가능하다
    assert "password" in out
    assert "API_KEY" in out


def test_bearer_header_and_db_url_credentials() -> None:
    out = redact_text("Authorization: Bearer abcdefghijklmnop\npostgresql://ctx:s3cr3tpw@db:5432/ctx")
    assert "abcdefghijklmnop" not in out
    assert "s3cr3tpw" not in out
    # 호스트/DB 이름은 진단에 필요하므로 남는다
    assert "postgresql://ctx:[REDACTED]@db:5432/ctx" in out


def test_private_key_block_is_masked_across_newlines() -> None:
    block = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
    assert redact_text(f"키를 붙여넣었다:\n{block}\n끝") == "키를 붙여넣었다:\n[REDACTED:private-key]\n끝"


def test_email_is_masked_as_pii() -> None:
    assert "dev@example.com" not in redact_text("담당자는 dev@example.com 이다")


def test_commit_hash_is_not_masked() -> None:
    """40자 커밋 해시는 흔하므로 살아 있어야 한다 (규칙은 41자 이상만 잡는다)."""
    sha = "a" * 40
    assert sha in redact_text(f"fix 는 {sha} 커밋에 있다")


def test_redact_walks_nested_containers() -> None:
    payload = {
        "refs": ["server/src/contexthub/store.py"],
        "content": "토큰 ghp_" + "z" * 30 + " 를 썼다",
        "meta": {"tags": ("sk-" + "Q" * 32,)},
        "count": 3,
        "ok": True,
        "none": None,
    }
    out = redact(payload)
    assert out["refs"] == payload["refs"]
    assert "[REDACTED:github-token]" in out["content"]
    assert out["meta"]["tags"] == ("[REDACTED:api-key]",)
    # 비문자열 값은 그대로 통과한다
    assert out["count"] == 3 and out["ok"] is True and out["none"] is None


def test_empty_values_pass_through() -> None:
    assert redact_text("") == ""
    assert redact_text(None) is None


def test_double_redaction_is_stable() -> None:
    # 세션 발췌는 hook 과 서버에서 두 번 마스킹된다
    raw = "token=abcd1234secret, Authorization: Bearer abcdefghijklmnop, a@b.com"
    once = redact_text(raw)
    assert redact_text(once) == once


def test_hook_copy_matches_server() -> None:
    import importlib.util
    from pathlib import Path

    from contexthub import redaction

    path = Path(__file__).resolve().parents[2] / "client" / "hooks" / "_redaction.py"
    spec = importlib.util.spec_from_file_location("hook_redaction", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert [(p.pattern, p.flags, r) for p, r in mod._RULES] == [(p.pattern, p.flags, r) for p, r in redaction._RULES]
