"""port-forward(127.0.0.1) 외 접근 차단, 설정 이름 충돌 방지."""

from __future__ import annotations

from fastapi.testclient import TestClient

from contexthub.app import app, mcp_app
from contexthub import auth
from contexthub.config import Settings

BODY = {"repo": "example-org/airflow-dags", "pr_number": 7, "github_login": "someone-else",
        "session_ref": "s1", "text": "왜냐하면"}


def test_non_loopback_is_rejected_except_healthz():
    remote = TestClient(app, client=("10.109.0.213", 43800))   # 다른 파드
    assert remote.get("/healthz").status_code == 200           # kubelet 프로브
    assert remote.post("/mcp", json={}).status_code == 401           # 원격 MCP 는 ID 토큰이 필요하다 (D-37)
    assert remote.post("/other", json={}).status_code == 403
    # /v1 은 가드를 지나 엔드포인트가 토큰을 요구한다 (D-31)
    assert remote.post("/v1/excerpts", json=BODY).status_code == 401


def test_loopback_passes_guard():
    local = TestClient(app, client=("127.0.0.1", 38230))      # kubectl port-forward
    assert local.post("/v1/excerpts", json={}).status_code == 422   # 가드를 지나 검증 단계까지 간다


def test_k8s_service_link_env_does_not_break_settings(monkeypatch):
    monkeypatch.setenv("CONTEXTHUB_PORT", "tcp://10.109.166.59:8765")
    monkeypatch.setenv("CONTEXTHUB_SERVICE_HOST", "10.109.166.59")
    assert Settings().port == 8765
    monkeypatch.setenv("CONTEXTHUB_HTTP_PORT", "9000")
    assert Settings().port == 9000


def test_v1_token_identity_overrides_claimed_login(database, monkeypatch):
    seen = {}
    monkeypatch.setattr(auth, "verify", lambda t: auth.Identity("a@example.com", "Author-A") if t == "good" else
                        (_ for _ in ()).throw(auth.AuthError("bad")))
    monkeypatch.setattr("contexthub.store.add_excerpt", lambda repo, n, login, *a: seen.setdefault("login", login) or 1)
    remote = TestClient(app, client=("10.0.0.9", 1))
    r = remote.post("/v1/excerpts", json=BODY, headers={"Authorization": "Bearer good"})
    assert r.status_code == 202 and seen["login"] == "Author-A"          # 본문의 someone-else 는 무시
    assert remote.post("/v1/excerpts", json=BODY, headers={"Authorization": "Bearer bad"}).status_code == 403


def test_auth_rejects_other_domain_and_unmapped(monkeypatch):
    monkeypatch.setattr(auth.id_token, "verify_token", lambda *a, **k: {
        "iss": "https://accounts.google.com", "hd": "gmail.com", "email": "x@gmail.com", "email_verified": True})
    import pytest
    with pytest.raises(auth.AuthError, match="계정만"):
        auth.verify("t")
    monkeypatch.setattr(auth.id_token, "verify_token", lambda *a, **k: {
        "iss": "https://accounts.google.com", "hd": "example.com", "email": "new@example.com", "email_verified": True})
    with pytest.raises(auth.AuthError, match="매핑이 없다"):
        auth.verify("t")


TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
              "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                   "io.modelcontextprotocol/clientCapabilities": {}}}}
MCP_HEADERS = {"Host": "localhost:8765", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list",
               "Accept": "application/json, text/event-stream"}


def test_remote_mcp_needs_company_token(database, monkeypatch):
    claims = {"iss": "https://accounts.google.com", "hd": "example.com", "email": "reader@example.com",
              "email_verified": True, "exp": 9_999_999_999}
    calls = []
    def fake(token, *a, **k):
        calls.append(token)
        if token == "good":
            return claims
        if token == "gmail":
            return {**claims, "hd": "gmail.com"}
        raise ValueError("bad signature")
    monkeypatch.setattr(auth.id_token, "verify_token", fake)
    monkeypatch.setattr(auth, "_CACHE", {})
    # 폴러·job worker 없이 MCP 세션 매니저만 띄운다
    monkeypatch.setattr(app.router, "lifespan_context", lambda _a: mcp_app.router.lifespan_context(mcp_app))
    with TestClient(app, client=("10.0.0.9", 1)) as remote:
        assert remote.post("/mcp", json=TOOLS_LIST, headers={**MCP_HEADERS, "Authorization": "Bearer bad"}).status_code == 403
        assert remote.post("/mcp", json=TOOLS_LIST, headers={**MCP_HEADERS, "Authorization": "Bearer gmail"}).status_code == 403
        for _ in range(2):   # GitHub 매핑이 없는 계정도 조회는 된다
            r = remote.post("/mcp", json=TOOLS_LIST, headers={**MCP_HEADERS, "Authorization": "Bearer good"})
            assert r.status_code == 200 and "context_search" in r.text
        # 공개 도메인 외 Host 는 SDK 의 DNS rebinding 방어가 막는다
        evil = remote.post("/mcp", json=TOOLS_LIST, headers={**MCP_HEADERS, "Host": "evil.example", "Authorization": "Bearer good"})
        assert evil.status_code == 421
    assert calls.count("good") == 1                                    # 검증 결과는 만료까지 캐시
