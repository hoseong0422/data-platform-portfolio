"""Slack 스레드 수집 미리보기 (D-41) — 대상자 참여 스레드만, 근거 ts 없는 문장 제거, 바뀐 스레드만 다시 요약,
비밀값 마스킹·이름 제거, 미리보기는 수집 대상자만."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from contexthub import slack_collect, store, ui
from contexthub.app import app
from contexthub.config import settings

ME, SJ, OTHER = "U0ME", "U0SJ", "U0XX"
CH = "C0DATA"


@pytest.fixture()
def targets(monkeypatch):
    monkeypatch.setattr(settings, "people", {"Author-A": ME, "author-s": SJ, "someone": OTHER})
    monkeypatch.setattr(settings, "slack_collect_logins", ["Author-A", "author-s"])
    monkeypatch.setattr(settings, "slack_collect_enabled", True)


def msg(ts, user, text, **kw):
    return {"ts": ts, "user": user, "text": text, **kw}


class FakeSlack:
    def __init__(self, threads):
        self.threads = threads            # {thread_ts: [messages]}
        self.replies_called: list[str] = []

    async def users_conversations(self, **kw):
        return {"channels": [{"id": CH, "name": "data-eng"}]}

    async def conversations_history(self, **kw):
        out = []
        for ts, ms in self.threads.items():
            replies = ms[1:]
            users = sorted({m["user"] for m in replies})
            out.append({**ms[0], "thread_ts": ts, "reply_count": len(replies), "reply_users": users[:1],
                        "reply_users_count": len(users), "latest_reply": ms[-1]["ts"]})
        return {"messages": out}

    async def conversations_replies(self, channel, ts, **kw):
        self.replies_called.append(ts)
        return {"messages": self.threads[ts]}

    async def chat_getPermalink(self, channel, message_ts):
        return {"permalink": f"https://ws.slack.com/archives/{channel}/p{message_ts.replace('.', '')}"}


class FakeLLM:
    def __init__(self, answer):
        self.answer = answer
        self.prompts: list[str] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    async def create(self, **kw):
        self.prompts.append(kw["messages"][0]["content"])
        return SimpleNamespace(model="m", stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps(self.answer))])


ANSWER = {
    "kind": "decision", "status": "decided", "title": "ad_event_log 적재 중지",
    "points": [{"text": "ad_event_log 적재를 중지하기로 했다", "ts": ["100.2"]},
               {"text": "근거 없는 추측 문장", "ts": ["999.9"]}],
    "assets": ["ad_event_log", "없는_테이블"],
}


def threads():
    return {
        # 대상자(SJ)가 답글을 단 결정 스레드
        "100.1": [msg("100.1", OTHER, "ad_event_log 정리할까요? <@U0SJ> xoxb-1234567890-abcdefghij"),
                  msg("100.2", SJ, "중지합시다 https://github.com/example-org/airflow-dags/pull/454 PROJ-5678"),
                  msg("100.3", ME, "진행합니다", subtype=None)],
        # 대상자가 없는 스레드 — reply_users 만 보고 열지 않는다
        "200.1": [msg("200.1", OTHER, "점심 뭐 먹죠"), msg("200.2", OTHER, "국밥")],
    }


def run(slack, llm):
    return asyncio.run(slack_collect.collect_once(slack, llm))


def test_collects_only_target_threads_with_cited_points(database, targets):
    slack, llm = FakeSlack(threads()), FakeLLM(ANSWER)
    stats = run(slack, llm)
    assert stats == {"channels": 1, "threads_seen": 1, "summarized": 1}
    assert slack.replies_called == ["100.1"]                         # 대상자 없는 스레드는 답글도 안 읽는다
    [t] = store.list_slack_threads()
    assert t["participants"] == ["Author-A", "author-s"]
    assert [p["text"] for p in t["points"]] == ["ad_event_log 적재를 중지하기로 했다"]   # 근거 ts 없는 문장 제거
    assert t["assets"] == ["ad_event_log"]                            # 원문에 없는 자산 이름 제거
    assert t["pr_urls"] == ["https://github.com/example-org/airflow-dags/pull/454"] and t["jira_keys"] == ["PROJ-5678"]
    prompt = llm.prompts[0]
    assert "xoxb-1234567890" not in prompt and "[REDACTED:slack-token]" in prompt
    assert "U0SJ" not in prompt and "U0ME" not in prompt and "@P2" in prompt   # 사람 ID 대신 참여자 표시


def test_unchanged_thread_is_not_resummarized_and_new_reply_resets_review(database, targets):
    th = threads()
    slack, llm = FakeSlack(th), FakeLLM(ANSWER)
    run(slack, llm)
    [t] = store.list_slack_threads()
    store.review_slack_thread(t["id"], "adopted", "a@example.com")
    run(slack, llm)
    assert len(llm.prompts) == 1                                      # 새 답글이 없으면 다시 요약하지 않는다
    th["100.1"].append(msg("100.4", OTHER, "번복: 유지하기로"))
    run(slack, llm)
    assert len(llm.prompts) == 2
    [t] = store.list_slack_threads()
    assert t["review"] == "pending" and t["reviewed_by"] is None     # 바뀐 요약은 다시 검토한다


def test_no_valid_points_becomes_none(database, targets):
    llm = FakeLLM({**ANSWER, "points": [{"text": "근거 없음", "ts": ["1.1"]}]})
    run(FakeSlack(threads()), llm)
    assert store.list_slack_threads() == []
    [t] = store.list_slack_threads(include_none=True)
    assert (t["kind"], t["status"], t["points"]) == ("none", "none", [])


def test_no_targets_records_error(database, monkeypatch):
    monkeypatch.setattr(settings, "people", {})
    monkeypatch.setattr(settings, "slack_collect_logins", [])
    run(FakeSlack({}), FakeLLM(ANSWER))
    [r] = store.last_slack_runs()
    assert r["finished_at"] and "수집 대상자" in r["error"]


def test_seconds_until_next_run():
    at = datetime(2026, 11, 3, 21, 30, tzinfo=UTC)                     # KST 11-04 06:30
    assert slack_collect._seconds_until(7, at) == 30 * 60
    assert slack_collect._seconds_until(6, at) == 23.5 * 3600


def test_message_link():
    link = slack_collect.message_link("https://ws.slack.com/archives/C1/p100", "C1", "100.1", "100.2")
    assert link == "https://ws.slack.com/archives/C1/p1002?thread_ts=100.1&cid=C1"


# ---------------------------------------------------------------- 미리보기 화면
@pytest.fixture()
def client():
    return TestClient(app, client=("10.0.0.5", 1), follow_redirects=False)


def login(monkeypatch, login_name):
    monkeypatch.setattr(ui, "_user", lambda request: {"email": "x@example.com", "name": "X", "github_login": login_name})
    monkeypatch.setattr(ui, "_expected_csrf", lambda request: "t")


def test_preview_only_for_targets(client, database, targets, monkeypatch):
    run(FakeSlack(threads()), FakeLLM(ANSWER))
    login(monkeypatch, "someone")
    assert client.get("/ui/slack").status_code == 404
    assert "/ui/slack" not in client.get("/ui").text                 # 메뉴도 안 보인다
    login(monkeypatch, "author-s")
    r = client.get("/ui/slack")
    assert r.status_code == 200 and "ad_event_log 적재 중지" in r.text
    [t] = store.list_slack_threads()
    assert "p1002?thread_ts=100.1" in client.get(f"/ui/slack/{t['id']}").text   # 근거 링크는 상세 화면에
    assert "/ui/slack" in client.get("/ui").text


def test_review_and_csrf(client, database, targets, monkeypatch):
    run(FakeSlack(threads()), FakeLLM(ANSWER))
    [t] = store.list_slack_threads()
    login(monkeypatch, "Author-A")
    assert client.post(f"/ui/slack/{t['id']}/review", data={"csrf": "bad", "review": "adopted"}).status_code == 403
    r = client.post(f"/ui/slack/{t['id']}/review", data={"csrf": "t", "review": "adopted"})
    assert r.status_code == 303
    assert store.list_slack_threads(review="adopted")[0]["reviewed_by"] == "x@example.com"


def test_not_in_pr_context_search(database, targets):
    run(FakeSlack(threads()), FakeLLM(ANSWER))
    assert store.search("ad_event_log") == []                        # PR 맥락 검색과는 섞지 않는다 (Slack 은 따로, D-48)
    assert store.search_slack("ad_event_log") == []                  # 채택 전에는 MCP 에도 안 나온다
