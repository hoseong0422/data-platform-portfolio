"""Slack HITL — PR 작성자 DM 으로 초안·질문을 보내고 버튼·모달로 결정을 받는다.

- 초안은 채널이 아니라 **작성자 DM** 으로 간다 (2026-10-29 결정, 교차 리뷰 #6).
- Socket Mode: 서버가 Slack 으로 나가는 연결이라 공개 URL 이 필요 없다. 연결은 하나여야 하므로 replicas 1.
- 버튼 핸들러는 3초 안에 ack 해야 해서 에이전트를 직접 부르지 않는다. 수정 요청·이유 입력은 revise job 을
  큐에 넣기만 하고, 재작성은 job worker 가 한다.
- 버튼 값은 revision id 다. store.decide 가 "열린 최신 revision" 일 때만 전이하므로 오래된 버튼은 무효 (교차 리뷰 #10).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from . import store
from .config import settings
from .redaction import redact_text
from .rendering import pr_url

log = logging.getLogger(__name__)

_CHUNK = 2900  # section 블록 text 상한 3000자


def to_mrkdwn(md: str) -> str:
    md = re.sub(r"^#{1,6}\s*(.+)$", r"*\1*", md, flags=re.M)
    md = re.sub(r"\*\*(.+?)\*\*", r"*\1*", md)
    return md


def _sections(text: str) -> list[dict[str, Any]]:
    blocks = []
    buf = ""
    for line in text.splitlines(keepends=True):
        if len(buf) + len(line) > _CHUNK:
            blocks.append(buf)
            buf = ""
        buf += line[:_CHUNK]
    if buf.strip():
        blocks.append(buf)
    return [{"type": "section", "text": {"type": "mrkdwn", "text": b}} for b in blocks[:40]]


def _button(text: str, action_id: str, rid: int, style: str | None = None) -> dict[str, Any]:
    b: dict[str, Any] = {"type": "button", "text": {"type": "plain_text", "text": text}, "action_id": action_id,
                         "value": str(rid)}
    if style:
        b["style"] = style
    return b


def revision_blocks(rid: int) -> tuple[str, list[dict[str, Any]]]:
    rev = store.revision(rid)
    b = store.pull_bundle(rev["subject_id"])
    link = f"<{pr_url(b)}|#{b['number']} {b['title']}>"
    if rev["action"] == "ask_why":
        head = f"PR {link} 이 머지됐습니다. 이 변경의 이유를 알려주세요."
        buttons = [_button("이유 입력", "ctx_answer", rid, "primary"), _button("이대로 저장", "ctx_approve", rid),
                   _button("저장 안 함", "ctx_reject", rid, "danger")]
        top = [{"type": "section", "text": {"type": "mrkdwn", "text": f"{head}\n> {rev['question']}"}}]
    elif rev["action"] == "recommend_skip":
        head = f"PR {link} — 남길 맥락이 적어 보입니다. 저장할지 정해 주세요."
        buttons = [_button("저장 안 함", "ctx_reject", rid, "primary"), _button("그래도 저장", "ctx_approve", rid),
                   _button("내용 보태기", "ctx_feedback", rid)]
        top = [{"type": "section", "text": {"type": "mrkdwn", "text": f"{head}\n> {rev['question'] or ''}"}}]
    else:
        head = f"PR {link} 의 맥락 초안입니다. 승인하면 팀이 검색·조회할 수 있게 저장됩니다."
        buttons = [_button("승인", "ctx_approve", rid, "primary"), _button("수정 요청", "ctx_feedback", rid),
                   _button("저장 안 함", "ctx_reject", rid, "danger")]
        top = [{"type": "section", "text": {"type": "mrkdwn", "text": head}}]
    body = _sections(to_mrkdwn(redact_text(rev["markdown"]) or ""))
    notes = review_note_blocks(json.loads(rev.get("review_notes_json") or "[]"))
    blocks = [*top, {"type": "divider"}, *body, *notes,
              {"type": "context", "elements": [{"type": "mrkdwn", "text": f"v{rev['version']} · {rev['agent_model']}"}]},
              {"type": "actions", "block_id": f"ctx_{rid}", "elements": buttons}]
    return head, blocks


_VERDICT = {"confirmed": "✔︎ 확인됨", "corrected": "✎ 바로잡음", "unverified": "? 확인 못함"}


def review_note_blocks(notes: list[dict[str, str]]) -> list[dict[str, Any]]:
    """작성자 입력 속 기술 주장을 에이전트가 어떻게 확인했는지 — 승인 전에 작성자가 보게 한다."""
    if not notes:
        return []
    lines = [f"{_VERDICT.get(n.get('verdict', ''), n.get('verdict', ''))} {n.get('claim', '')} — {n.get('note', '')}"
             for n in notes]
    text = redact_text("*입력하신 내용 확인*\n" + "\n".join(lines)) or ""
    return [{"type": "divider"}, {"type": "section", "text": {"type": "mrkdwn", "text": text[:_CHUNK]}}]


def _closed_blocks(blocks: list[dict[str, Any]], note: str) -> list[dict[str, Any]]:
    kept = [blk for blk in blocks if blk.get("type") != "actions"]
    return [*kept, {"type": "context", "elements": [{"type": "mrkdwn", "text": note}]}]


class SlackBridge:
    def __init__(self) -> None:
        self.app = AsyncApp(token=settings.slack_bot_token)
        self.handler = AsyncSocketModeHandler(self.app, settings.slack_app_token)
        self._warned: set[int] = set()
        self._register()

    async def start(self) -> None:
        await self.handler.connect_async()
        log.info("slack socket mode connected")

    async def stop(self) -> None:
        await self.handler.close_async()

    # ------------------------------------------------------------ 보내기
    async def notify(self, rid: int) -> None:
        if store.message_for(rid):
            return
        rev = store.revision(rid)
        # 백필은 DM 을 보내지 않는다 (선택적 DM 확인은 후속 기능)
        if rev["status"] not in ("proposed", "question") or rev["origin"] != "merge":
            return
        b = store.pull_bundle(rev["subject_id"])
        uid = store.slack_user_for(b["author_login"])
        if not uid:
            if rid not in self._warned:
                log.warning("PR 작성자 %s 의 Slack 매핑이 없음 — CONTEXTHUB_PEOPLE 에 추가 필요 (revision %s)",
                            b["author_login"], rid)
                self._warned.add(rid)
            return
        await self._close_superseded(rev["subject_id"], rid)
        channel = (await self.app.client.conversations_open(users=uid))["channel"]["id"]
        head, blocks = revision_blocks(rid)
        resp = await self.app.client.chat_postMessage(channel=channel, text=head, blocks=blocks)
        store.record_message(rid, resp["channel"], resp["ts"])

    async def _close_superseded(self, subject_id: int, keep: int) -> None:
        for old in store.superseded_posted(subject_id, keep):
            await self._finish_message(old, "↪︎ 새 초안으로 대체됨")

    async def _finish_message(self, rid: int, note: str) -> None:
        msg = store.message_for(rid)
        if not msg:
            return
        head, blocks = revision_blocks(rid)
        await self.app.client.chat_update(channel=msg["channel_id"], ts=msg["ts"], text=head,
                                          blocks=_closed_blocks(blocks, note))

    # ------------------------------------------------------------ 받기
    def _is_author(self, rid: int, user_id: str) -> bool:
        rev = store.revision(rid)
        b = store.pull_bundle(rev["subject_id"])
        return store.slack_user_for(b["author_login"]) == user_id

    def _register(self) -> None:
        app = self.app

        async def deny(body: dict[str, Any], respond, text: str) -> None:
            await respond(text=text, response_type="ephemeral", replace_original=False)

        @app.action("ctx_approve")
        async def approve(ack, body, respond):  # noqa: ANN001
            await ack()
            rid, user = int(body["actions"][0]["value"]), body["user"]["id"]
            if not self._is_author(rid, user):
                return await deny(body, respond, "PR 작성자만 결정할 수 있습니다.")
            if not store.decide(rid, "approved", user):
                return await deny(body, respond, "이미 처리됐거나 새 초안으로 대체된 요청입니다.")
            await self._finish_message(rid, f"✅ 승인됨 · <@{user}>")

        @app.action("ctx_reject")
        async def reject(ack, body, respond):  # noqa: ANN001
            await ack()
            rid, user = int(body["actions"][0]["value"]), body["user"]["id"]
            if not self._is_author(rid, user):
                return await deny(body, respond, "PR 작성자만 결정할 수 있습니다.")
            if not store.decide(rid, "rejected", user):
                return await deny(body, respond, "이미 처리됐거나 새 초안으로 대체된 요청입니다.")
            await self._finish_message(rid, f"🗑 저장 안 함 · <@{user}>")

        async def open_input(ack, body, client, respond, kind: str) -> None:  # noqa: ANN001
            await ack()
            rid, user = int(body["actions"][0]["value"]), body["user"]["id"]
            if not self._is_author(rid, user):
                return await deny(body, respond, "PR 작성자만 입력할 수 있습니다.")
            title = "이유 입력" if kind == "answer" else "수정 요청"
            hint = "이 변경을 한 이유를 적어 주세요" if kind == "answer" else "고칠 점이나 보탤 내용을 적어 주세요"
            await client.views_open(trigger_id=body["trigger_id"], view={
                "type": "modal", "callback_id": "ctx_input", "private_metadata": f"{rid}:{kind}",
                "title": {"type": "plain_text", "text": title}, "submit": {"type": "plain_text", "text": "보내기"},
                "blocks": [{"type": "input", "block_id": "text", "label": {"type": "plain_text", "text": hint},
                            "element": {"type": "plain_text_input", "action_id": "v", "multiline": True}}],
            })

        @app.action("ctx_answer")
        async def answer(ack, body, client, respond):  # noqa: ANN001
            await open_input(ack, body, client, respond, "answer")

        @app.action("ctx_feedback")
        async def feedback(ack, body, client, respond):  # noqa: ANN001
            await open_input(ack, body, client, respond, "feedback")

        @app.view("ctx_input")
        async def submit(ack, body, view):  # noqa: ANN001
            rid_s, kind = view["private_metadata"].split(":")
            rid, user = int(rid_s), body["user"]["id"]
            rev = store.revision(rid)
            if not self._is_author(rid, user) or rev["status"] not in ("proposed", "question"):
                return await ack(response_action="errors",
                                 errors={"text": "이미 처리됐거나 새 초안으로 대체된 요청입니다."})
            await ack()
            text = view["state"]["values"]["text"]["v"]["value"] or ""
            iid = store.add_author_input(rid, kind, text, user)
            store.enqueue_job(rev["subject_id"], "revise", f"revise:{rid}:{iid}")
            await self._finish_message(rid, "⏳ 입력을 반영해 다시 쓰는 중입니다")
