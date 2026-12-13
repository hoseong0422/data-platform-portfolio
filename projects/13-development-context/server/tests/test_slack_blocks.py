"""DM 메시지 구성: action 별 버튼, 마크다운 변환, 마스킹."""

from __future__ import annotations

from contexthub import store
from contexthub.slack_app import _closed_blocks, revision_blocks, to_mrkdwn
from test_store import ingest


def _rev(sid, action, markdown="## 왜\n**OOM** 때문", question=None):
    return store.add_revision(sid, action=action, markdown=markdown, question=question, quality="ok", refs=[],
                              agent_model="claude-opus-5-5", inputs_digest="d")


def _buttons(blocks):
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


def test_buttons_per_action(database):
    sid = ingest(1)
    assert _buttons(revision_blocks(_rev(sid, "draft"))[1]) == ["ctx_approve", "ctx_feedback", "ctx_reject"]
    _, blocks = revision_blocks(_rev(sid, "ask_why", question="왜 되돌렸나요?"))
    assert _buttons(blocks) == ["ctx_answer", "ctx_approve", "ctx_reject"]
    assert "왜 되돌렸나요?" in blocks[0]["text"]["text"]
    assert _buttons(revision_blocks(_rev(sid, "recommend_skip"))[1])[0] == "ctx_reject"


def test_closed_message_has_no_buttons(database):
    _, blocks = revision_blocks(_rev(ingest(1), "draft"))
    closed = _closed_blocks(blocks, "✅ 승인됨")
    assert not _buttons(closed) and closed[-1]["elements"][0]["text"] == "✅ 승인됨"


def test_mrkdwn_and_long_body_split(database):
    assert to_mrkdwn("## 왜\n**굵게**") == "*왜*\n*굵게*"
    _, blocks = revision_blocks(_rev(ingest(1), "draft", markdown="## 왜\n" + ("가" * 100 + "\n") * 80))
    sections = [b for b in blocks if b["type"] == "section"]
    assert len(sections) >= 3 and all(len(b["text"]["text"]) <= 3000 for b in sections)


def test_review_notes_shown_in_dm_not_in_markdown(database):
    sid = ingest(1)
    rid = store.add_revision(sid, action="draft", markdown="## 왜\n키 대신 WI", question=None, quality="ok", refs=[],
                             agent_model="m", inputs_digest="d",
                             review_notes=[{"claim": "WI 는 임시 토큰", "verdict": "corrected", "note": "단기 액세스 토큰"}])
    _, blocks = revision_blocks(rid)
    texts = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert any("✎ 바로잡음 WI 는 임시 토큰 — 단기 액세스 토큰" in t for t in texts)
    assert "바로잡음" not in store.revision(rid)["markdown"]
    assert revision_blocks(_rev(sid, "draft"))[1][-2]["type"] == "context"   # 메모가 없으면 블록도 없다
