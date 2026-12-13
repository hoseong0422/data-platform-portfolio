"""맨 위 요약 (0.9.0): 새 맥락은 요약이 첫 섹션, 기존 맥락은 cli summarize 가 요약만 붙여 새 버전으로 공개한다."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from contexthub import agent, cli, store, ui
from contexthub.app import app
from contexthub.rendering import insert_summary, render_context, summary_of
from test_agent import FakeClient, resp
from test_store import ingest

OLD = "# P001 수정\nPR #21 · 머지 2026-10-29 · 작성 Author-A\n\n## 왜\n- 이유 (작성 세션)\n\n## 운영 주의\n- 순서 지킬 것\n\n근거: abcdef1\n"


def test_summary_is_required_and_rendered_first():
    assert agent.OUTPUT_SCHEMA["properties"]["sections"]["required"][0] == "summary"
    b = {"title": "t", "number": 1, "merged_at": "2026-11-09", "author_login": "a", "work_items": [], "assets": [],
         "reverts": [], "siblings": []}
    md = render_context(b, {"summary": "- 바꿈\n- 이유", "why": "- 이유", "operations": "- 주의"}, [])
    assert md.index("## 요약") < md.index("## 왜") < md.index("## 운영 주의")
    assert summary_of(md) == "- 바꿈\n- 이유"


def test_insert_summary_keeps_body_and_is_idempotent():
    md = insert_summary(OLD, "- 요약 줄")
    assert md.replace("## 요약\n- 요약 줄\n\n", "") == OLD
    assert summary_of(md) == "- 요약 줄"
    assert insert_summary(md, "- 다른 요약") == md
    assert summary_of(OLD) == ""


async def test_summarize_calls_model_without_tools():
    client = FakeClient([resp("end_turn", [NS_text(json.dumps({"summary": "- 한 줄"}))])])
    s, model = await agent.summarize(OLD + "token=abcd1234secret", client)
    assert (s, model) == ("- 한 줄", "claude-opus-5-5")
    call = client.calls[0]
    assert "tools" not in call and "abcd1234secret" not in call["messages"][0]["content"]


def NS_text(text):
    from types import SimpleNamespace as NS
    return NS(type="text", text=text)


async def test_cli_summarize_adds_new_published_version(database, monkeypatch):
    sid = ingest(21, author="Author-A", title="P001 수정")
    store.add_revision(sid, action="draft", markdown=OLD, question=None, quality="ok", refs=["abcdef1"],
                       agent_model="m", inputs_digest="d", origin="backfill", publish=True)

    async def fake(markdown, client=None):
        return "- P001 바꿈\n- 이유", "claude-opus-5-5"
    monkeypatch.setattr(agent, "summarize", fake)
    await cli._summarize(limit=10, dry_run=True)
    assert summary_of(store.pull_bundle(sid)["current"]["markdown"]) == ""      # dry-run 은 저장하지 않는다
    await cli._summarize(limit=10, dry_run=False)
    cur = store.pull_bundle(sid)["current"]
    assert cur["version"] == 2 and summary_of(cur["markdown"]) == "- P001 바꿈\n- 이유"
    assert (cur["action"], cur["quality"], cur["origin"], json.loads(cur["refs_json"])) == ("draft", "ok", "backfill",
                                                                                          ["abcdef1"])
    await cli._summarize(limit=10, dry_run=False)                               # 다시 돌려도 새 버전을 만들지 않는다
    assert store.pull_bundle(sid)["current"]["version"] == 2


def test_list_shows_summary(database, monkeypatch):
    sid = ingest(21, author="Author-A", title="P001 수정")
    store.add_revision(sid, action="draft", markdown=insert_summary(OLD, "- 요약에만 있는 문구"), question=None,
                       quality="ok", refs=[], agent_model="m", inputs_digest="d", publish=True)
    monkeypatch.setattr(ui, "_user", lambda request: {"email": "b@example.com", "name": "B", "github_login": None})
    r = TestClient(app, client=("10.0.0.5", 1), follow_redirects=False).get("/ui/contexts")
    assert "요약에만 있는 문구" in r.text and "순서 지킬 것" not in r.text
