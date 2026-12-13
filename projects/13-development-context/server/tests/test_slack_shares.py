"""공유 스레드 합치기 (D-50): 다른 채널의 수집된 스레드 하나를 링크로 공유한 스레드는 원래 스레드에 합친다.
덧붙인 말은 원래 스레드 요약 입력에 넣고, 공유 스레드가 채택돼 있었으면 원래 스레드가 채택을 이어받는다."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from contexthub import mcp_server, slack_collect, store, ui
from contexthub.app import app
from test_slack_collect import ME, OTHER, SJ, msg, targets  # noqa: F401

DEVOPS, CELL, MISC = "C0DEVOPS", "C0CELL", "C0MISC"
ORIG = "1794208063.659959"                # #devops-문의 원래 스레드
SHARE = "1794213052.879199"               # #data-cell 공유 스레드
NAMES = {DEVOPS: "devops-문의", CELL: "data-cell", MISC: "misc"}


def link(ch, ts):
    return f"https://ws.slack.com/archives/{ch}/p{ts.replace('.', '')}"


class MultiSlack:
    def __init__(self, channels, order=(DEVOPS, CELL, MISC)):
        self.channels = channels          # {channel: {thread_ts: [messages]}}
        self.order = order

    async def users_conversations(self, **kw):
        return {"channels": [{"id": c, "name": NAMES[c]} for c in self.order if c in self.channels]}

    async def conversations_history(self, channel=None, latest=None, **kw):
        threads = self.channels[channel]
        if latest is not None:                                 # 링크 메시지 한 건
            ms = [m for th in threads.values() for m in th if m["ts"] == latest]
            return {"messages": [{**ms[0], "reply_count": len(threads.get(latest, [])) - 1}] if ms else []}
        out = []
        for ts, ms in threads.items():
            users = sorted({m["user"] for m in ms[1:]})
            out.append({**ms[0], "thread_ts": ts, "reply_count": len(ms) - 1, "reply_users": users,
                        "reply_users_count": len(users), "latest_reply": ms[-1]["ts"]})
        return {"messages": out}

    async def conversations_replies(self, channel, ts, **kw):
        return {"messages": self.channels[channel][ts]}

    async def chat_getPermalink(self, channel, message_ts):
        return {"permalink": link(channel, message_ts)}


class EchoLLM:
    """프롬프트에 있는 메시지 ts 를 근거로 그대로 돌려준다 — 공유 메시지가 입력에 들어갔는지 결과로 확인한다."""

    def __init__(self):
        self.prompts: list[str] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    async def create(self, **kw):
        prompt = kw["messages"][0]["content"]
        self.prompts.append(prompt)
        import re
        ts = re.findall(r"\[ts=([^\]]+)\]", prompt)
        points = [{"text": f"근거 {t}", "ts": [t]} for t in ts]
        title = "PSC 전환" if "PSC" in prompt else "기타"
        answer = {"kind": "decision", "status": "decided", "title": title, "summary": "- 요약",
                  "points": points, "assets": []}
        return SimpleNamespace(model="m", stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps(answer))])


def orig_thread():
    return [msg(ORIG, OTHER, "Airflow service-f DB 를 PSC 엔드포인트로 바꿉니다"),
            msg("1794208100.000100", SJ, "확인했습니다")]


def share_thread(extra=True):
    # 수집되지 않은 스레드(C0TICKET 요청 티켓) 링크도 함께 — 수집한 스레드가 아니라 세지 않는다
    ms = [msg(SHARE, SJ, f"공유 <{link(DEVOPS, ORIG)}|PSC 전환> 요청 {link('C0TICKET', '1793787297.263159')}")]
    if extra:
        ms.append(msg("1794213085.399699", ME, "Redash 도 같이 바꿉니다"))
    return ms


def run(slack, llm):
    return asyncio.run(slack_collect.collect_once(slack, llm))


def test_share_is_merged_into_original_with_its_comment(database, targets):
    llm = EchoLLM()
    run(MultiSlack({DEVOPS: {ORIG: orig_thread()}, CELL: {SHARE: share_thread()}}), llm)
    [t] = store.list_slack_threads()                            # 카드 하나
    assert t["channel_id"] == DEVOPS and t["share_count"] == 1
    texts = [p["text"] for p in t["points"]]
    assert f"근거 {CELL}:1794213085.399699" in texts             # 공유하며 덧붙인 말이 원래 요약 근거로
    assert "<shared_in>" in llm.prompts[-1] and "Redash 도 같이" in llm.prompts[-1]
    [s] = store.slack_shares(t["id"])
    assert (s["channel_id"], s["points"], s["summary"]) == (CELL, [], "")
    assert store.slack_counts()["total"] == 1


def test_share_collected_first_is_merged_later_and_adoption_is_inherited(database, targets):
    llm = EchoLLM()
    # 원래 스레드에 아직 수집 대상자가 없다 → 공유 스레드만 따로 요약된다
    orig = [msg(ORIG, OTHER, "Airflow service-f DB 를 PSC 엔드포인트로 바꿉니다"), msg("1794208100.000100", OTHER, "네")]
    slack = MultiSlack({DEVOPS: {ORIG: orig}, CELL: {SHARE: share_thread()}}, order=(CELL, DEVOPS))
    run(slack, llm)
    [a] = store.list_slack_threads()
    assert a["channel_id"] == CELL and a["linked"][0]["ok"]
    store.review_slack_thread(a["id"], "adopted", "a@example.com")
    orig.append(msg("1794210000.000100", SJ, "Redash 도 확인"))   # 이제 대상자가 참여 → 원래 스레드 수집
    run(slack, llm)
    [t] = store.list_slack_threads()
    assert t["channel_id"] == DEVOPS and t["review"] == "adopted" and t["reviewed_by"] == "a@example.com"
    assert [s["id"] for s in store.slack_shares(t["id"])] == [a["id"]]


import pytest  # noqa: E402


@pytest.mark.parametrize("order", [(DEVOPS, MISC, CELL), (MISC, DEVOPS, CELL)])
def test_link_to_many_collected_threads_is_not_merged(database, targets, order):
    other_ts = "1794200000.000100"
    multi = [msg("1794220000.000100", SJ, f"정리 {link(DEVOPS, ORIG)} 와 {link(MISC, other_ts)}"),
             msg("1794220001.000100", ME, "둘을 묶어 새로 논의")]
    run(MultiSlack({DEVOPS: {ORIG: orig_thread()},
                    MISC: {other_ts: [msg(other_ts, SJ, "다른 논의"), msg("1794200001.000100", ME, "ok")]},
                    CELL: {"1794220000.000100": multi}}, order=order), EchoLLM())
    assert len(store.list_slack_threads()) == 3                         # 수집한 스레드 둘을 엮은 논의는 따로


def test_ui_and_mcp_see_only_original(database, targets, monkeypatch):
    run(MultiSlack({DEVOPS: {ORIG: orig_thread()}, CELL: {SHARE: share_thread()}}), EchoLLM())
    [t] = store.list_slack_threads()
    [s] = store.slack_shares(t["id"])
    monkeypatch.setattr(ui, "_user", lambda request: {"email": "x@example.com", "name": "X", "github_login": "author-s"})
    client = TestClient(app, client=("10.0.0.5", 1), follow_redirects=False)
    detail = client.get(f"/ui/slack/{t['id']}").text
    assert "공유된 곳" in detail and "#data-cell" in detail and link(CELL, SHARE) in detail
    assert client.get(f"/ui/slack/{s['id']}").headers["location"] == f"/ui/slack/{t['id']}"
    assert "공유 1곳" in client.get("/ui/slack").text
    store.review_slack_thread(t["id"], "adopted", "a@example.com")
    by_share_link = asyncio.run(mcp_server.context_slack_thread(link(CELL, SHARE)))
    assert by_share_link.startswith("# [Slack 논의] PSC 전환")                    # 공유 링크로도 원래 스레드
    assert "채택된 Slack 논의가 아니다" in asyncio.run(mcp_server.context_slack_thread(str(s["id"])))
    assert asyncio.run(mcp_server.context_search("PSC")).count("[slack ") == 1


def test_purging_original_takes_its_shares(database, targets):
    run(MultiSlack({DEVOPS: {ORIG: orig_thread()}, CELL: {SHARE: share_thread()}}), EchoLLM())
    [t] = store.list_slack_threads()
    store.review_slack_thread(t["id"], "dropped", "a@example.com")
    database.execute("UPDATE slack_threads SET reviewed_at = '2020-01-01T00:00:00Z' WHERE id = ?", (t["id"],))
    store.purge_dropped_slack_threads(7)
    assert database.execute("SELECT COUNT(*) FROM slack_threads").fetchone()[0] == 0
    assert database.execute("SELECT COUNT(*) FROM slack_thread_tombstones").fetchone()[0] == 2


def test_merge_existing_shares_backfill(database, targets, monkeypatch):
    """0.12.0 전에 따로 요약된 공유 스레드를 합친다 — 원래 스레드 요약에 반영, 채택 이어받기."""
    channels = {DEVOPS: {ORIG: orig_thread()}, CELL: {SHARE: share_thread()}}
    real = slack_collect._share_target
    monkeypatch.setattr(slack_collect, "_share_target", lambda *a: None)     # 옛 버전처럼 따로 요약
    run(MultiSlack(channels), EchoLLM())
    monkeypatch.setattr(slack_collect, "_share_target", real)
    assert len(store.list_slack_threads()) == 2
    share = next(t for t in store.list_slack_threads() if t["channel_id"] == CELL)
    store.review_slack_thread(share["id"], "adopted", "a@example.com")
    dry = asyncio.run(slack_collect.merge_existing_shares(MultiSlack(channels), EchoLLM(), dry_run=True))
    assert dry == {"merged": 1} and len(store.list_slack_threads()) == 2
    stats = asyncio.run(slack_collect.merge_existing_shares(MultiSlack(channels), EchoLLM()))
    assert stats == {"merged": 1}
    [t] = store.list_slack_threads()
    assert t["channel_id"] == DEVOPS and t["review"] == "adopted" and t["share_count"] == 1
    assert f"근거 {CELL}:1794213085.399699" in [p["text"] for p in t["points"]]


def test_reply_link_without_thread_ts_is_read():
    class S:
        async def conversations_history(self, **kw):
            return {"messages": []}                                  # history 에는 답글이 없다

        async def conversations_replies(self, channel, ts, **kw):
            return {"messages": [msg("1793787000.000100", OTHER, "요청"), msg(ts, SJ, "답글 내용")]}
    [g] = asyncio.run(slack_collect.fetch_linked(S(), [("C0TICKET", "1793787297.263159", None)]))
    assert g["ok"] and [m["text"] for m in g["messages"]] == ["답글 내용"]
