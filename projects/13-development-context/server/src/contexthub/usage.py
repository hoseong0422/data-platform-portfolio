"""조회 기록 (0.8.1, design.md D-42).

MCP 도구와 UI 검색이 무엇을 찾았고 결과가 몇 건이었는지, 누가 찾았는지 남긴다. 목적은 검색 실패율
(결과 없음·곧바로 다른 말로 재검색)을 재서 벡터 검색 도입 시점을 정하는 것이다 (D-38·D-39).

- 누가: 원격 MCP 는 `app._mcp_token_gate` 가 검증한 Google ID 토큰의 이메일을 `current_user` 에 넣는다.
  미들웨어가 넘기는 요청 처리는 이 컨텍스트를 복사해 이어 받으므로 도구 함수에서 읽힌다. 토큰이 없는
  127.0.0.1(port-forward) 호출은 None.
- result_ids 의 음수는 Slack 스레드 id 다(채택된 Slack 논의, D-48). 양수는 PR 맥락 subject id.
- 기록 실패가 조회를 막으면 안 된다 — 예외는 로그만 남기고 삼킨다.
"""

from __future__ import annotations

import logging
import time
from contextvars import ContextVar

from . import store
from .config import settings

log = logging.getLogger(__name__)

current_user: ContextVar[str | None] = ContextVar("contexthub_user", default=None)


def record(source: str, tool: str, query: str, result_ids: list[int], started: float,
           user_email: str | None = None) -> None:
    try:
        store.add_usage(source, tool, query, user_email if user_email is not None else current_user.get(),
                        result_ids, int((time.monotonic() - started) * 1000), settings.usage_retention_days)
    except Exception:  # noqa: BLE001
        log.exception("조회 기록 실패 (조회는 계속)")
