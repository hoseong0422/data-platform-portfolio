"""채택된 Slack 논의를 MCP 가 참고한다 (D-48): 채택만, 검색·자산 이력·Jira 키에 [slack N] 으로 덧붙이고,
context_slack_thread 는 id·Slack 링크 둘 다 받는다."""

from __future__ import annotations

import asyncio

from contexthub import mcp_server, store
from test_slack_collect import ANSWER, FakeLLM, FakeSlack, run, targets, threads  # noqa: F401
from test_store import ingest


def collected(answer=None):
    run(FakeSlack(threads()), FakeLLM(answer or {**ANSWER, "summary": "- ad_event_log 적재 중지\n- 비용"}))
    [t] = store.list_slack_threads()
    return t


def call(fn, *a):
    return asyncio.run(fn(*a))


def test_only_adopted_threads_reach_mcp(database, targets):
    t = collected()
    assert "[slack" not in call(mcp_server.context_search, "ad_event_log")
    store.review_slack_thread(t["id"], "adopted", "a@example.com")
    out = call(mcp_server.context_search, "ad_event_log 중지")
    assert f"[slack {t['id']}] [Slack 결정·확정 · #data-eng" in out and "(PR 맥락 결과 없음)" in out
    assert "ad_event_log 적재 중지 — ad_event_log 적재 중지" in out    # 제목 — 요약 첫 줄
    row = store.usage_rows()[-1]
    assert row["result_ids"] == f"[{-t['id']}]" and row["result_count"] == 1   # 음수 = Slack
    store.review_slack_thread(t["id"], "dropped", "a@example.com")
    assert "[slack" not in call(mcp_server.context_search, "ad_event_log")


def test_asset_and_work_item_history_append_slack(database, targets):
    t = collected({**ANSWER, "assets": ["ad_event_log"]})
    store.review_slack_thread(t["id"], "adopted", "a@example.com")
    sid = ingest(21, title="P001 수정")                                 # 작업 키 PROJ-1234
    store.add_revision(sid, action="draft", markdown="## 결정\n- 바꿈", question=None, quality="ok", refs=[],
                       agent_model="m", inputs_digest="d", publish=True)
    out = call(mcp_server.context_work_item, "PROJ-5678")            # 스레드 원문에 PROJ-1234 이 있다
    assert out.startswith("(이 작업 키로 묶인 PR 맥락 없음)") and f"[slack {t['id']}]" in out
    assert "## 관련 Slack 논의" not in call(mcp_server.context_work_item, "PROJ-1234")   # PR 만 있는 키는 그대로
    assert f"[slack {t['id']}]" in call(mcp_server.context_asset_history, "ad_event_log")
    assert call(mcp_server.context_asset_history, "없는자산") == "결과 없음"
    assert store._asset_match("proj.dataset.table", "dataset.table") and not store._asset_match("a.b", "b2")


def test_slack_thread_by_id_or_link(database, targets):
    t = collected({**ANSWER, "status": "proposed", "summary": "- 중지 제안"})
    assert "채택된 Slack 논의가 아니다" in call(mcp_server.context_slack_thread, str(t["id"]))
    store.review_slack_thread(t["id"], "adopted", "a@example.com")
    by_id = call(mcp_server.context_slack_thread, f"slack {t['id']}")
    assert by_id.startswith("⚠️ 제안 — 확정 아님") and "# [Slack 논의] ad_event_log 적재 중지" in by_id
    assert "근거 https://ws.slack.com/archives/C0DATA/p1002?thread_ts=100.1" in by_id and "## 요약" in by_id
    # 실제 Slack ts 는 10.6 자리다 — 링크의 p 뒤 16자리에서 ts 를 되살린다
    database.execute("UPDATE slack_threads SET thread_ts = '1700000000.000100'")
    parent = call(mcp_server.context_slack_thread, "https://ws.slack.com/archives/C0DATA/p1700000000000100")
    assert parent.startswith("⚠️ 제안 — 확정 아님")
    reply = "https://ws.slack.com/archives/C0DATA/p1700000300000200?thread_ts=1700000000.000100&cid=C0DATA"
    assert call(mcp_server.context_slack_thread, reply) == parent     # 답글 링크도 그 스레드로 찾는다
    assert "아니다" in call(mcp_server.context_slack_thread, "https://ws.slack.com/archives/C0OTHER/p1700000000000100")
