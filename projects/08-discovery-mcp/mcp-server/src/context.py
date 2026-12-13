"""요청 컨텍스트 전파용 ContextVar 모음.

HTTP 모드에서 인증 미들웨어(server.py)가 채우고,
- 감사 로깅이 user/ip 를 읽고
- discovery/client.py 가 사용자 Credentials 를 읽어 BQ Client 를 만든다.

stdio 로컬 모드에서는 아무도 set 하지 않으므로 전부 기본값(None) → ADC 폴백.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from google.oauth2.credentials import Credentials

current_user_email: ContextVar[Optional[str]] = ContextVar("current_user_email", default=None)
current_client_ip: ContextVar[Optional[str]] = ContextVar("current_client_ip", default=None)
current_google_creds: ContextVar[Optional["Credentials"]] = ContextVar("current_google_creds", default=None)
