"""transcript JSONL 에서 세션 발췌를 allowlist 로 뽑는다.

trigger-hitl.md §3 / 교차 리뷰 P1 #1. 측정 근거는 docs/redesign/spike-results.md S1.
"user 텍스트만" 규칙은 실제 transcript 에서 통하지 않는다. user 문자열 메시지 안에
`<bash-stdout>`·`<local-command-stdout>`·`<task-notification>`·붙여넣기 같은 기계 출력이
섞여 들어오기 때문이다. 그래서 "무엇을 버릴지" 가 아니라 "무엇만 남길지" 로 정한다.

남기는 것
- user: 사람이 직접 친 텍스트. 태그 블록(`<x>...</x>`)은 종류를 가리지 않고 통째로 제거한다.
  Orca 가 user 메시지로 넣는 평문 기계 텍스트도 뺀다(D-54) — 워커 디스패치 브리프는 `=== TASK ===` 앞의
  머리말을, agent mail 은 봉투를 지우고 코디네이터가 쓴 본문은 남긴다. 이름 짓기 요청·재시작 안내·새 메일 알림은
  통째로 뺀다.
- assistant: `text` 블록만. 코드 펜스는 쿼리 결과·로그를 옮겨 적는 곳이라 제거한다.

버리는 것: tool_use / tool_result / thinking / image, 메타·compact 요약·사이드체인 레코드,
그리고 위 규칙을 거친 뒤 비어 버린 메시지.

hook 에 들어갈 코드이므로 표준 라이브러리만 쓴다 (CLAUDE.md 불변조건 3).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

# 레코드 단위로 버리는 플래그. isCompactSummary 는 이전 대화 전체 요약이라 명령 출력까지 담고 있다.
_SKIP_FLAGS = ("toolUseResult", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly", "isSidechain")

# 짝이 맞는 태그 블록. 태그 이름을 열거하지 않는 이유: Claude Code·Orca·플러그인이 새 태그를
# 계속 추가하므로 denylist 는 금방 낡는다. 사람이 `<table>` 을 직접 쳤다면 같이 지워지지만,
# 맥락 손실보다 유출이 더 비싸다.
_TAG_BLOCK = re.compile(r"<([A-Za-z][\w-]{1,40})(?:\s[^>]*)?>.*?</\1>", re.S)
_LONE_TAG = re.compile(r"</?[A-Za-z][\w-]{1,40}(?:\s[^>]*)?/?>")
_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_BLANKS = re.compile(r"\n{3,}")

CODE_PLACEHOLDER = "[코드 블록 생략]"

# Orca 기계 텍스트 (D-54). 태그가 없는 평문 user 메시지라 위 태그 제거를 그대로 통과한다.
# transcript 메타데이터로는 사람 입력과 구분되지 않는다 — Orca 세션은 사람 입력도 브리프도
# entrypoint=orca, promptSource=sdk, turnOrigin=sdk 다. 그래서 본문으로 판별한다.
# 메인 세션은 PR 을 만들지 않으므로 메인이 정리한 의견·사용자 결정은 브리프 TASK 본문과 agent mail 본문으로만
# 워커 발췌에 들어간다. 그래서 머리말·봉투만 지우고 본문은 남긴다(사용자 결정, 2026-12-03).
# 판별은 메시지 첫 줄 완전 일치·줄 단위로 좁게 한다. Orca 가 형식을 바꾸면 사람 입력을 잘못 지우는 쪽보다
# 기계 텍스트가 남는 쪽이 낫다.
_ORCA_BRIEF = "You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n"
# 머리말(세션 ID·task ID·orchestration CLI 안내)과 TASK 본문의 경계. 본문에 같은 표지가 인용돼도 첫 번째가 경계다.
# 2026-12 기준 TASK 는 브리프의 마지막 절이라 뒤에 붙는 꼬리말은 없다.
_ORCA_TASK = re.compile(r"^=== TASK ===[ \t]*$", re.M)
# agent mail 머리 줄: `──── From: <보낸 쪽> (<id>) (<status|dispatch|question|worker_done …>) ────`
_ORCA_MAIL = re.compile(r"──── From: [^\n]* \([a-z_]+\) ────[ \t]*\n")
# 봉투 줄: 기계 JSON·reply/send 명령·세션 ID 가 든 대괄호 줄과 닫는 가로줄. Subject·본문 줄은 남긴다.
_ORCA_MAIL_LINE = re.compile(
    r"^(?:\[(?:Payload|Reply|To give this worker more work|Agent mail)\b[^\n]*\]|─{20,})[ \t]*(?:\n|\Z)", re.M)
# 통째로 버리는 Orca 요청: 채팅 이름 짓기(첫 요청의 사본이라 원본이 같은 대화에 있다), 재시작 뒤 이어 하기 안내.
_ORCA_DROP = (
    "Name this chat from the user's first request.\n",
    "Orca restarted, which stopped what you were doing:",
    "Orca restarted. Resume the original unfinished user task",
)
# 코디네이터 세션에 오는 새 메일 알림. 내용은 없고 check 명령만 있다 — 메시지 전체가 이 한 줄일 때만 버린다.
_ORCA_NOTICE = re.compile(r"You have \d+ orchestration messages?\. Run `orca orchestration check[^`\n]*`\.\s*")


def _strip_orca(text: str) -> str:
    if text.startswith(_ORCA_DROP) or _ORCA_NOTICE.fullmatch(text):
        return ""
    if text.startswith(_ORCA_BRIEF):
        m = _ORCA_TASK.search(text)
        return text[m.end():] if m else ""          # 표지가 없으면 무엇이 본문인지 모르므로 통째로 버린다
    m = _ORCA_MAIL.match(text)
    if m:
        return _ORCA_MAIL_LINE.sub("", text[m.end():])
    return text


def _strip_tags(text: str) -> str:
    # 중첩 태그를 위해 바뀌지 않을 때까지 반복한다.
    prev = None
    while prev != text:
        prev, text = text, _TAG_BLOCK.sub("", text)
    return _LONE_TAG.sub("", text)


def _clean(text: str, role: str) -> str:
    if role == "user":
        text = _strip_tags(_strip_orca(text))
    else:
        text = _FENCE.sub(CODE_PLACEHOLDER, text)
    return _BLANKS.sub("\n\n", text).strip()


def _texts(content: object) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return []


def extract(path: str | Path, start_line: int = 0) -> tuple[list[tuple[str, str]], int]:
    """(role, text) 목록과 다음 시작 줄 번호를 돌려준다.

    start_line 은 "이미 보낸 구간" 의 끝이다. 실제 offset 확정은 서버 202 수신 뒤에만 한다(리뷰 #7).
    """
    out: list[tuple[str, str]] = []
    n = start_line
    with open(path, encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh, start=1):
            if n <= start_line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            role = rec.get("type")
            if role not in ("user", "assistant") or any(rec.get(k) for k in _SKIP_FLAGS):
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            for raw in _texts(msg.get("content")):
                text = _clean(raw, role)
                if text and text != CODE_PLACEHOLDER:
                    out.append((role, text))
    return out, n



def records(path: str | Path) -> tuple[list[dict], list[str]]:
    """세션 백필용 (D-40). allowlist 를 통과한 메시지마다 줄 번호·시각·브랜치·작업 폴더를 붙여 돌려주고,
    PR 주소가 어디서 처음 나오는지 찾을 수 있게 원문 줄(도구 결과 포함)도 돌려준다 — 원문은 구간 판정에만 쓰고 보내지 않는다."""
    out: list[dict] = []
    lines: list[str] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for n, line in enumerate(fh):
            lines.append(line)
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            role = rec.get("type")
            if role not in ("user", "assistant") or any(rec.get(k) for k in _SKIP_FLAGS):
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            for raw in _texts(msg.get("content")):
                text = _clean(raw, role)
                if text and text != CODE_PLACEHOLDER:
                    out.append({"line": n, "role": role, "text": text, "ts": rec.get("timestamp") or "",
                                "branch": rec.get("gitBranch") or "", "cwd": rec.get("cwd") or ""})
    return out, lines
