"""secret/PII 마스킹.

design.md D-11. v2 에서 경계를 넓혔다 (교차 리뷰 #4): **저장뿐 아니라 모든 외부 송신**
— Anthropic API 로 보내는 에이전트 입력, Slack DM — 이 같은 `redact()` 를 통과한다.
호출 지점은 store.py(저장), agent.py(입력 조립), slack_app.py(게시) 세 곳이다.

hook 쪽 사본은 client/hooks/_redaction.py — 표준 라이브러리만 쓰는 hook 이 이 패키지를
import 할 수 없어서 둔 사본이며, 규칙이 어긋나지 않는지 tests/test_redaction.py 가 비교한다.
"""

from __future__ import annotations

import re
from typing import Any

_RULES: list[tuple[re.Pattern[str], str]] = [
    # private key block
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED:private-key]"),
    # cloud / vcs / chat tokens
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:aws-access-key]"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "[REDACTED:aws-temp-key]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED:github-token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED:github-token]"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), "[REDACTED:slack-token]"),
    (re.compile(r"\bxapp-[A-Za-z0-9-]{10,}\b"), "[REDACTED:slack-token]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED:api-key]"),
    (re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}\b"), "[REDACTED:google-oauth-token]"),
    # JWT
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED:jwt]"),
    # Authorization 헤더.
    # key=value 규칙보다 반드시 먼저 와야 한다. 뒤에 두면 `Authorization: Bearer <token>` 에서
    # key=value 가 값으로 "Bearer" 를 먹고 정작 토큰은 그대로 남는다.
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer [REDACTED]"),
    # key=value 형태 (따옴표 포함/미포함 모두)
    (
        re.compile(
            r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key|"
            r"client[_-]?secret|private[_-]?key|authorization)\b"
            # (?!\[REDACTED) — hook 과 서버가 두 번 마스킹해도 "[REDACTED]]" 처럼 깨지지 않게 한다
            r"(\s*[:=]\s*)(?!\[REDACTED)(\"[^\"]{4,}\"|'[^']{4,}'|[^\s,;)}\]]{4,})"
        ),
        r"\1\2[REDACTED]",
    ),
    # 이메일 (PII)
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED:email]"),
    # DB 접속 문자열의 자격증명
    (re.compile(r"\b([a-z][a-z0-9+.-]*)://([^:/\s]+):([^@/\s]+)@"), r"\1://\2:[REDACTED]@"),
    # 40자 이상 hex (해시가 아닌 secret 가능성) — 커밋 해시 40자는 흔하므로 41자 이상만
    (re.compile(r"\b[0-9a-fA-F]{41,}\b"), "[REDACTED:hex-secret]"),
]


def redact_text(value: str | None) -> str | None:
    if not value:
        return value
    out = value
    for pattern, replacement in _RULES:
        out = pattern.sub(replacement, out)
    return out


def redact(value: Any) -> Any:
    """str / list[str] / dict 를 재귀적으로 마스킹한다."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, tuple):
        return tuple(redact(v) for v in value)
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    return value
