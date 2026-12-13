"""요청 단위 컨텍스트.

server.py(인증 미들웨어)가 OAuth 로 확인한 사용자 이메일을 심고, sheets_client/access_policy 가
읽는다. server 를 import 하면 순환 import 가 생기므로 별도 모듈로 둔다.

asyncio.to_thread 는 호출 시점의 컨텍스트를 복사해 스레드에서 실행하므로, 도구 본문이
스레드에서 돌아도 이 값을 그대로 읽을 수 있다.
"""

from contextvars import ContextVar
from typing import Optional

# 예외 정책 판정에 쓰는 사용자 식별자는 반드시 이 값(서버가 검증한 OAuth 이메일)만 쓴다.
# 도구 인자로 이메일을 받지 않는다.
current_user_email: ContextVar[Optional[str]] = ContextVar("current_user_email", default=None)
