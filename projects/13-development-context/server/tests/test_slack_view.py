"""Slack 수집 0.10.0 (D-46·D-47): 목록은 제목+3줄 요약, 상세는 전체 내용, 링크된 메시지도 요약 입력에,
버린 스레드는 휴지통에 7일 두었다가 지우고 새 답글 없이는 되살리지 않는다."""

from __future__ import annotations

import asyncio

from contexthub import slack_collect, store
from contexthub.config import settings
from test_slack_collect import ANSWER, CH, ME, OTHER, SJ, FakeLLM, FakeSlack, client, login, msg, targets  # noqa: F401

OTHER_CH = "C0OTHER"
SUMMARY = "- ad_event_log 적재 중지\n- 비용 때문\n- Logstash 정리 남음"


class LinkSlack(FakeSlack):
    """다른 채널 메시지(링크 대상)를 읽을 수 있는 가짜. 봇이 없는 채널은 not_in_channel."""

    def __init__(self, threads, others):
        super().__init__(threads)
        self.others = others              # {(channel, ts): [message(+replies)]}

    async def conversations_history(self, channel=None, latest=None, **kw):
        if latest is None:
            return await super().conversations_history(**kw)
        if (channel, latest) not in self.others:
            raise RuntimeError("not_in_channel")
        return {"messages": self.others[(channel, latest)][:1]}

    async def conversations_replies(self, channel, ts, **kw):
        if channel == CH:
            return await super().conversations_replies(channel, ts, **kw)
        return {"messages": self.others[(channel, ts)]}


def link_threads():
    return {"100.1": [
        msg("100.1", OTHER, "이 건 참고 <https://ws.slack.com/archives/C0OTHER/p3001000000000100|원래 논의> "
                            "그리고 https://ws.slack.com/archives/C0SECRET/p4001000000000000"),
        msg("100.2", SJ, "중지합시다"),
    ]}


def others():
    return {(OTHER_CH, "3001000000.000100"): [msg("3001000000.000100", OTHER, "ad_event_log 는 비용이 커서 끄자는 얘기", reply_count=1),
                                  msg("3001000000.000200", ME, "Logstash 도 같이 정리 필요")]}


def answer():
    return {**ANSWER, "summary": SUMMARY,
            "points": [{"text": "적재를 중지하기로 했다", "ts": ["100.2"]},
                       {"text": "비용이 커서 끄자는 논의가 먼저 있었다", "ts": [f"{OTHER_CH}:3001000000.000100"]},
                       {"text": "읽지 못한 채널 근거", "ts": ["C0SECRET:4001000000.000000"]}]}


def run(slack, llm):
    return asyncio.run(slack_collect.collect_once(slack, llm))


def test_linked_messages_are_summarized_and_citable(database, targets):
    llm = FakeLLM(answer())
    run(LinkSlack(link_threads(), others()), llm)
    prompt = llm.prompts[0]
    assert "<linked_messages>" in prompt and "[ts=C0OTHER:3001000000.000100]" in prompt and "Logstash 도 같이" in prompt
    [t] = store.list_slack_threads()
    assert [p["text"] for p in t["points"]] == ["적재를 중지하기로 했다", "비용이 커서 끄자는 논의가 먼저 있었다"]
    assert t["summary"] == SUMMARY
    assert [(lk["channel_id"], lk["ok"], lk["message_count"]) for lk in t["linked"]] == [
        (OTHER_CH, True, 2), ("C0SECRET", False, 0)]
    assert slack_collect.message_link(t["permalink"], CH, "100.1", f"{OTHER_CH}:3001000000.000100") == \
        "https://ws.slack.com/archives/C0OTHER/p3001000000000100"


def test_list_shows_summary_and_detail_shows_everything(client, database, targets, monkeypatch):  # noqa: F811
    run(LinkSlack(link_threads(), others()), FakeLLM(answer()))
    [t] = store.list_slack_threads()
    login(monkeypatch, "author-s")
    listing = client.get("/ui/slack").text
    assert "Logstash 정리 남음" in listing and "비용이 커서 끄자는 논의가 먼저 있었다" not in listing
    detail = client.get(f"/ui/slack/{t['id']}").text
    assert "비용이 커서 끄자는 논의가 먼저 있었다" in detail and "archives/C0OTHER/p3001000000000100" in detail
    assert "읽지 못함" in detail


def test_dropped_goes_to_trash_and_is_purged_without_revival(client, database, targets, monkeypatch):  # noqa: F811
    th = link_threads()
    slack, llm = LinkSlack(th, others()), FakeLLM(answer())
    run(slack, llm)
    [t] = store.list_slack_threads()
    login(monkeypatch, "author-s")
    client.post(f"/ui/slack/{t['id']}/review", data={"csrf": "t", "review": "dropped"})
    assert store.list_slack_threads() == [] and store.slack_counts()["dropped"] == 1
    assert "6일 뒤 삭제" in client.get("/ui/slack?review=dropped").text or \
        "7일 뒤 삭제" in client.get("/ui/slack?review=dropped").text
    assert t["title"] not in client.get("/ui/slack").text
    database.execute("UPDATE slack_threads SET reviewed_at = '2020-01-01T00:00:00Z'")
    client.get("/ui/slack")                                            # 화면을 열 때도 지난 것을 비운다
    assert store.list_slack_threads(review="any", include_none=True) == []
    run(slack, llm)                                                    # 새 답글이 없으면 되살리지 않는다
    assert store.list_slack_threads(review="any", include_none=True) == [] and len(llm.prompts) == 1
    th["100.1"].append(msg("100.3", ME, "다시 논의: 유지하기로"))
    run(slack, llm)                                                    # 새 답글이 달리면 새 논의로 다시 수집
    [t2] = store.list_slack_threads()
    assert t2["review"] == "pending"


def test_resummarize_keeps_review(database, targets, monkeypatch):
    monkeypatch.setattr(settings, "slack_collect_lookback_days", 14)
    slack = LinkSlack(link_threads(), others())
    run(slack, FakeLLM({**answer(), "summary": ""}))
    [t] = store.list_slack_threads()
    store.review_slack_thread(t["id"], "adopted", "a@example.com")
    stats = asyncio.run(slack_collect.resummarize_all(slack, FakeLLM(answer())))
    assert stats == {"threads": 1, "summarized": 1}
    [t] = store.list_slack_threads()
    assert t["summary"] == SUMMARY and t["review"] == "adopted"        # 정리 방식만 바뀐 것이라 검토 유지


def test_list_is_newest_activity_first_not_summary_time(database, targets):
    base = {"channel_id": CH, "channel_name": "data-eng", "permalink": "https://ws.slack.com/archives/C0DATA/p1",
            "message_count": 2, "participants": ["author-s"], "kind": "decision", "status": "decided",
            "summary": "", "points": [{"text": "x", "ts": ["1"]}], "model": "m", "inputs_digest": "d"}
    for ts, last, title in [("1700000000.000100", "1700000500.000100", "오래된 논의"),
                            ("1700100000.000100", "1700900000.000100", "최근 답글 논의"),
                            ("1700500000.000100", "1700500100.000100", "중간 논의")]:
        store.upsert_slack_thread({**base, "thread_ts": ts, "started_at": ts, "last_reply_ts": last, "title": title})
    # 오래된 논의를 마지막에 다시 요약해도(updated_at 최신) 순서는 마지막 메시지 시각으로 정해진다
    store.upsert_slack_thread({**base, "thread_ts": "1700000000.000100", "started_at": "x",
                               "last_reply_ts": "1700000500.000100", "title": "오래된 논의"}, keep_review=True)
    assert [t["title"] for t in store.list_slack_threads()] == ["최근 답글 논의", "중간 논의", "오래된 논의"]
