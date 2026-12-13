"""Google ID 토큰으로 요청자를 확인한다 (design.md D-31).

hook 은 브라우저 로그인을 할 수 없으므로, 개발자 노트북의 `gcloud auth print-identity-token` 이 발급한
Google ID 토큰을 Authorization 헤더로 보낸다. 서버는
  1. Google 서명·발급자·만료를 검증하고
  2. 회사 Workspace 계정(hd)인지, 이메일이 인증됐는지 확인한 뒤
  3. 이메일을 GitHub 로그인으로 바꾼다 (settings.github_logins)
그 GitHub 로그인이 곧 발췌의 주인이다 — hook 이 보낸 github_login 은 믿지 않는다 (교차 리뷰 #2 의 위조 경로를 닫는다).

MCP 조회(`/mcp`)는 같은 토큰으로 회사 계정인지만 본다 — 조회에는 GitHub 매핑이 필요 없다 (D-37).
MCP 는 도구 호출마다 토큰이 오므로, 검증된 토큰은 만료까지 메모리에 둔다(공개키 조회를 매번 하지 않게).
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from .config import settings

_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
_request = google_requests.Request()   # 공개키 조회용. 발췌 수신은 PR 생성 때만 일어나 호출이 드물다


class AuthError(Exception):
    pass


@dataclass
class Identity:
    email: str
    github_login: str


_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_MAX = 512


def _claims(token: str) -> dict:
    key = hashlib.sha256(token.encode()).hexdigest()
    hit = _CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        claims = id_token.verify_token(token, _request, audience=settings.id_token_audiences)
    except ValueError as exc:  # 서명·만료·audience 불일치
        raise AuthError(f"ID 토큰 검증 실패: {exc}") from exc
    if claims.get("iss") not in _ISSUERS:
        raise AuthError("Google 이 발급한 토큰이 아니다")
    if claims.get("hd") != settings.allowed_domain or not claims.get("email_verified"):
        raise AuthError(f"{settings.allowed_domain} 계정만 허용한다")
    if len(_CACHE) >= _CACHE_MAX:
        now = time.time()
        for k in [k for k, (exp, _) in _CACHE.items() if exp <= now] or list(_CACHE)[: _CACHE_MAX // 2]:
            _CACHE.pop(k, None)
    _CACHE[key] = (float(claims.get("exp", 0)), claims)
    return claims


def verify_reader(token: str) -> str:
    """MCP 조회용 — 회사 계정 이메일만 확인한다."""
    return str(_claims(token).get("email", "")).lower()


def verify(token: str) -> Identity:
    email = str(_claims(token).get("email", "")).lower()
    login = {k.lower(): v for k, v in settings.github_logins.items()}.get(email)
    if not login:
        raise AuthError(f"{email} 의 GitHub 로그인 매핑이 없다 (overlay config.githubLogins)")
    return Identity(email=email, github_login=login)
