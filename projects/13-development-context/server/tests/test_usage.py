"""조회 기록 (D-42) — 원격 MCP 는 토큰 이메일로 누가 찾았는지 남기고, 검색어는 마스킹, 오래된 기록은 지운다.
기록 실패가 조회를 막지 않는다."""

from __future__ import annotations

import importlib.util
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from contexthub import auth, store, ui, usage
from contexthub.app import app, mcp_app
from contexthub.mcp_server import mcp
from test_store import ingest

CALL = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "context_search", "arguments": {"query": "P001 xoxb-1234567890-abcdefghij"},
                   "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                             "io.modelcontextprotocol/clientCapabilities": {}}}}
HEADERS = {"Host": "localhost:8765", "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call",
           "Mcp-Name": "context_search", "Accept": "application/json, text/event-stream"}


def published(number=21):
    sid = ingest(number, author="Author-A", title="P001 수정")
    store.add_revision(sid, action="draft", markdown="## 결정\n- P001 바꿈", question=None, quality="ok", refs=[],
                       agent_model="m", inputs_digest="d", publish=True)
    return sid


@pytest.fixture()
def mcp_client(monkeypatch):
    monkeypatch.setattr(auth, "verify_reader", lambda t: "reader@example.com" if t == "good" else
                        (_ for _ in ()).throw(auth.AuthError("bad")))
    monkeypatch.setattr(app.router, "lifespan_context", lambda _a: mcp_app.router.lifespan_context(mcp_app))
    # SDK 세션 매니저는 프로세스당 한 번만 띄울 수 있다 — 다른 테스트가 먼저 띄웠어도 다시 띄우게 한다
    monkeypatch.setattr(mcp.session_manager, "_has_started", False)
    return app


def test_remote_mcp_search_records_who_and_redacts(database, mcp_client):
    sid = published()
    with TestClient(mcp_client, client=("10.0.0.9", 1)) as remote:
        r = remote.post("/mcp", json=CALL, headers={**HEADERS, "Authorization": "Bearer good"})
        assert r.status_code == 200 and "P001 수정" in r.json()["result"]["content"][0]["text"]
    [row] = store.usage_rows()
    assert (row["source"], row["tool"], row["user_email"], row["result_count"]) == ("mcp", "context_search",
                                                                                      "reader@example.com", 1)
    assert row["result_ids"] == f"[{sid}]"
    assert "xoxb-1234567890" not in row["query"] and "P001" in row["query"]
    assert usage.current_user.get() is None                           # 요청 밖으로 새지 않는다


def test_loopback_mcp_has_no_user(database, mcp_client):
    published()
    with TestClient(mcp_client, client=("127.0.0.1", 1)) as local:
        assert local.post("/mcp", json=CALL, headers=HEADERS).status_code == 200
    [row] = store.usage_rows()
    assert row["user_email"] is None


def test_ui_search_and_browse_are_recorded_separately(database, monkeypatch):
    published()
    monkeypatch.setattr(ui, "_user", lambda request: {"email": "b@example.com", "name": "B", "github_login": None})
    client = TestClient(app, client=("10.0.0.5", 1), follow_redirects=False)
    client.get("/ui/contexts")
    client.get("/ui/contexts?q=없는단어")
    rows = sorted(store.usage_rows(), key=lambda r: r["tool"])
    assert [(r["source"], r["tool"], r["query"], r["user_email"], r["result_count"]) for r in rows] == [
        ("ui", "ui_browse", "", "b@example.com", 1),
        ("ui", "ui_list", "q=없는단어", "b@example.com", 0),       # 검색 실패율은 ui_list 만으로 잰다 (D-42)
    ]


def test_ui_detail_and_home_views_are_recorded(database, monkeypatch):
    sid = published()
    monkeypatch.setattr(ui, "_user", lambda request: {"email": "b@example.com", "name": "B", "github_login": "author-a"})
    client = TestClient(app, client=("10.0.0.5", 1), follow_redirects=False)
    assert client.get(f"/ui/contexts/{sid}").status_code == 200
    assert client.get(f"/ui/contexts/{sid}?msg=저장했습니다").status_code == 200   # 작업 뒤 되돌아온 화면은 세지 않는다
    assert client.get("/ui").status_code == 200
    rows = {r["tool"]: r for r in store.usage_rows()}
    assert set(rows) == {"ui_detail", "ui_home"}
    assert (rows["ui_detail"]["query"], rows["ui_detail"]["result_ids"]) == ("example-org/airflow-dags#21", f"[{sid}]")
    assert rows["ui_home"]["result_count"] == 1                  # 홈에 보인 내 맥락 수


def test_old_rows_are_purged(database):
    store.add_usage("mcp", "context_search", "옛 검색", "a@example.com", [], 1, retention_days=180)
    database.execute("UPDATE usage_log SET at = '2020-01-01T00:00:00Z'")
    store.add_usage("mcp", "context_search", "새 검색", "a@example.com", [], 1, retention_days=180)
    assert [r["query"] for r in store.usage_rows()] == ["새 검색"]


def test_record_failure_does_not_break_lookup(database, monkeypatch):
    monkeypatch.setattr(store, "add_usage", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    usage.record("mcp", "context_search", "q", [], time.monotonic())   # 예외가 밖으로 나오지 않는다

