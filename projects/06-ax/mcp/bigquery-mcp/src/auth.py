import abc
import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from urllib.parse import urlencode

import google.auth
import httpx
import redis.asyncio as aioredis
from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from google.auth import credentials as ga_credentials
from google.auth import impersonated_credentials
from google.auth.transport import requests as google_auth_requests
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials

from config import settings

logger = logging.getLogger(__name__)

# 신원 확인용 scope(모드 공통). hd/email 클레임으로 사용자를 식별·검증한다.
_IDENTITY_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
]
# BigQuery 쿼리 실행에는 jobs.create 권한이 필요한데, bigquery.readonly 스코프로는
# 메타데이터/데이터 조회만 가능하고 쿼리 job 생성이 불가하다(SELECT도 job을 만든다).
# 따라서 full bigquery 스코프를 사용한다. 읽기 전용 보장은 토큰 스코프가 아니라
# 애플리케이션 레이어(execute_sql의 dry-run SELECT-only 검사)가 담당한다.
_BIGQUERY_SCOPE = "https://www.googleapis.com/auth/bigquery"


def oauth_scopes() -> list[str]:
    """auth_mode에 따른 OAuth scope.

    - oauth: bigquery + 신원 — 사용자 OAuth 자격증명으로 BQ를 직접 접근(per-user IAM).
    - dwd: 신원만 — BQ 접근은 서비스 계정의 도메인 전체 위임(DWD)이 사용자를 사칭해
      수행하므로 bigquery scope를 사용자 로그인에서 요청하지 않는다. 데이터셋 단위
      차등 권한은 위임된 사용자 본인의 BigQuery IAM이 그대로 강제한다.
    """
    if settings.auth_mode == "dwd":
        return list(_IDENTITY_SCOPES)
    return [_BIGQUERY_SCOPE, *_IDENTITY_SCOPES]

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URI = "https://www.googleapis.com/oauth2/v3/userinfo"


# ---------------------------------------------------------------------------
# DWD(Domain-Wide Delegation) 위임원 Credentials
# ---------------------------------------------------------------------------

_dwd_credentials_factory: Optional[Callable[[str], ga_credentials.Credentials]] = None


def _get_dwd_credentials_factory() -> Callable[[str], ga_credentials.Credentials]:
    """user_email을 받아 DWD 위임 credentials를 만들어주는 factory를 1회 생성해 캐싱한다.

    두 가지 위임원 방식 중 설정된 쪽으로 분기한다(키가 있으면 키 방식 우선):
    - 키 방식(로컬 테스트): 서비스 계정 키로 로컬 서명. with_subject()로 파생.
    - Workload Identity 방식(GKE, 키리스): 파드가 바인딩된 GSA(ambient credentials)로
      IAM Credentials API(signJwt)를 원격 호출해 서명 — 키 파일이 어디에도 존재하지 않는다.

    어느 쪽이든 반환된 factory 자체는 아직 아무 사용자 데이터에도 접근하지 못한다 —
    사용자별 credentials는 factory(user_email) 호출로 매번 새로 파생한다. 위임원이
    도메인 내 모든 사용자를 사칭할 수 있는 만큼, 여기서 발생하는 로그에는 키 원문을
    절대 남기지 않는다.
    """
    global _dwd_credentials_factory
    if _dwd_credentials_factory is not None:
        return _dwd_credentials_factory

    if settings.dwd_service_account_key_json:
        info = json.loads(settings.dwd_service_account_key_json)
        source = service_account.Credentials.from_service_account_info(
            info, scopes=[_BIGQUERY_SCOPE]
        )
        _dwd_credentials_factory = source.with_subject
    elif settings.dwd_target_principal:
        ambient_credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/iam"])
        target_principal = settings.dwd_target_principal

        def _factory(user_email: str) -> ga_credentials.Credentials:
            return impersonated_credentials.Credentials(
                source_credentials=ambient_credentials,
                target_principal=target_principal,
                target_scopes=[_BIGQUERY_SCOPE],
                subject=user_email,
            )

        _dwd_credentials_factory = _factory
    else:
        raise RuntimeError(
            "DWD_SERVICE_ACCOUNT_KEY_JSON 또는 DWD_TARGET_PRINCIPAL 중 하나는 설정되어야 합니다."
        )

    return _dwd_credentials_factory


# ---------------------------------------------------------------------------
# Token Store
# ---------------------------------------------------------------------------

class TokenStore(abc.ABC):
    """사용자 토큰 및 인증 플로우 데이터 저장소 추상 클래스."""

    @abc.abstractmethod
    async def save(self, key: str, data: dict, ttl: Optional[int] = None) -> None: ...

    @abc.abstractmethod
    async def get(self, key: str) -> Optional[dict]: ...

    @abc.abstractmethod
    async def delete(self, key: str) -> None: ...

    @abc.abstractmethod
    async def pop(self, key: str) -> Optional[dict]:
        """조회와 삭제를 원자적으로 수행한다(get+delete의 race-free 버전).

        일회용 인증 코드/플로우 상태를 소비할 때 사용한다. 콜백이 동시에 두 번
        들어와도(브라우저 더블파이어, LB 리트라이) 단 하나만 데이터를 받아
        같은 Google code를 두 번 교환하는 invalid_grant를 막는다.
        """
        ...


class MemoryTokenStore(TokenStore):
    """인메모리 토큰 저장소. 로컬 단일 인스턴스 전용."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[dict, float | None]] = {}

    async def save(self, key: str, data: dict, ttl: Optional[int] = None) -> None:
        expires_at = time.monotonic() + ttl if ttl is not None else None
        self._store[key] = (data, expires_at)

    def _pop_if_expired(self, key: str) -> Optional[dict]:
        entry = self._store.get(key)
        if not entry:
            return None

        data, expires_at = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return None
        return data

    async def get(self, key: str) -> Optional[dict]:
        return self._pop_if_expired(key)

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)

    async def pop(self, key: str) -> Optional[dict]:
        # dict.pop은 단일 이벤트 루프 내에서 원자적이다(await 경계 없음).
        data = self._pop_if_expired(key)
        if data is not None:
            self._store.pop(key, None)
        return data

    async def find_keys(self, prefix: str) -> list[str]:
        # 만료 항목을 정리하면서 dict 크기가 바뀔 수 있으므로 키 스냅샷을 순회한다.
        return [
            key for key in list(self._store)
            if key.startswith(prefix) and self._pop_if_expired(key) is not None
        ]


class RedisTokenStore(TokenStore):
    """Redis 기반 토큰 저장소. 멀티 파드(GKE) 환경용.

    키는 `{key_prefix}{key}`로 저장한다 — 하나의 Redis를 다른 MCP와 공유할 때
    keyspace를 분리해 교차 인증(`access:`)과 scope 불일치 덮어쓰기(`google:`)를 막는다.
    """

    def __init__(self, redis_url: str, key_prefix: str) -> None:
        self._redis = aioredis.from_url(redis_url, decode_responses=True)
        self._prefix = key_prefix

    async def save(self, key: str, data: dict, ttl: Optional[int] = None) -> None:
        value = json.dumps(data)
        if ttl is not None:
            await self._redis.setex(f"{self._prefix}{key}", ttl, value)
        else:
            await self._redis.set(f"{self._prefix}{key}", value)

    async def get(self, key: str) -> Optional[dict]:
        raw = await self._redis.get(f"{self._prefix}{key}")
        return json.loads(raw) if raw else None

    async def delete(self, key: str) -> None:
        await self._redis.delete(f"{self._prefix}{key}")

    async def pop(self, key: str) -> Optional[dict]:
        # GETDEL: 조회+삭제를 단일 원자 연산으로 수행(멀티 파드 간 race 방지).
        raw = await self._redis.getdel(f"{self._prefix}{key}")
        return json.loads(raw) if raw else None

    async def find_keys(self, prefix: str) -> list[str]:
        keys = []
        async for key in self._redis.scan_iter(match=f"{self._prefix}{prefix}*"):
            keys.append(key.removeprefix(self._prefix))
        return keys


def create_token_store() -> TokenStore:
    if settings.token_store_type == "redis":
        return RedisTokenStore(settings.redis_url, settings.redis_key_prefix)
    return MemoryTokenStore()


# ---------------------------------------------------------------------------
# OAuth Handler
# ---------------------------------------------------------------------------

class OAuthHandler:
    """Google OAuth 2.0 + MCP OAuth 엔드포인트 처리."""

    def __init__(self, token_store: TokenStore) -> None:
        self.token_store = token_store

    # ---- OAuth 서버 메타데이터 ----

    async def handle_metadata(self, request: Request) -> JSONResponse:
        base_url = str(request.base_url).rstrip("/")
        # issuer 스킴(http/https)은 커넥터 연결 실패의 단골 원인이다.
        # 프록시(LB/Istio) 뒤에서 X-Forwarded-Proto가 신뢰되지 않으면 base_url이
        # http로 잡혀 Claude가 issuer 불일치로 연결을 거부한다 → forwarded 헤더와 함께 기록.
        logger.info(json.dumps({
            "event": "oauth_metadata_served",
            "issuer": base_url,
            "scheme": request.url.scheme,
            "host": request.headers.get("host"),
            "xf_proto": request.headers.get("x-forwarded-proto"),
            "xf_host": request.headers.get("x-forwarded-host"),
        }))
        return JSONResponse({
            "issuer": base_url,
            "authorization_endpoint": f"{base_url}/oauth/authorize",
            "token_endpoint": f"{base_url}/oauth/token",
            "registration_endpoint": f"{base_url}/oauth/register",
            "revocation_endpoint": f"{base_url}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
        })

    # ---- Protected Resource Metadata (RFC 9728) ----

    async def handle_protected_resource(self, request: Request) -> JSONResponse:
        """OAuth 2.0 Protected Resource Metadata (RFC 9728).

        Claude 등 MCP 커넥터는 `/mcp` 401 응답의 `WWW-Authenticate: resource_metadata=...`
        또는 이 well-known 을 통해 "이 리소스를 인가하는 Authorization Server가 어디인지"를
        디스커버리한다. 이 문서가 없으면(404) 커넥터가 OAuth 시작점을 못 찾아 연결 단계에서 멈춘다.
        """
        base_url = str(request.base_url).rstrip("/")
        return JSONResponse({
            # 보호 리소스 식별자 = 실제 커넥터가 연결하는 MCP 엔드포인트 URL
            "resource": f"{base_url}/mcp",
            # 이 리소스를 인가하는 Authorization Server(=본 서버 자신)
            "authorization_servers": [base_url],
            "scopes_supported": oauth_scopes(),
            "bearer_methods_supported": ["header"],
        })

    # ---- Dynamic Client Registration (RFC 7591) ----

    async def handle_register(self, request: Request) -> JSONResponse:
        body = await request.json()
        redirect_uris = body.get("redirect_uris")
        allowed_redirect_uris = set(settings.allowed_oauth_redirect_uri_list)

        if (
            not isinstance(redirect_uris, list)
            or not redirect_uris
            or any(
                not isinstance(uri, str) or uri not in allowed_redirect_uris
                for uri in redirect_uris
            )
        ):
            logger.warning(json.dumps({
                "event": "client_registration_rejected",
                "reason": "invalid_redirect_uri",
                "client_name": body.get("client_name", ""),
            }))
            return JSONResponse(
                {
                    "error": "invalid_redirect_uri",
                    "error_description": "Claude의 허용된 OAuth callback URI만 등록할 수 있습니다.",
                },
                status_code=400,
            )

        client_id = secrets.token_urlsafe(16)

        await self.token_store.save(
            f"client:{client_id}",
            {
                "client_id": client_id,
                "redirect_uris": redirect_uris,
                "client_name": body.get("client_name", ""),
                "grant_types": body.get("grant_types", ["authorization_code"]),
                "response_types": body.get("response_types", ["code"]),
                "token_endpoint_auth_method": body.get("token_endpoint_auth_method", "none"),
                "created_at": time.time(),
            },
        )

        logger.info(json.dumps({"event": "client_registered", "client_id": client_id, "client_name": body.get("client_name", "")}))

        return JSONResponse({
            "client_id": client_id,
            "redirect_uris": redirect_uris,
            "client_name": body.get("client_name", ""),
            "grant_types": body.get("grant_types", ["authorization_code"]),
            "response_types": body.get("response_types", ["code"]),
            "token_endpoint_auth_method": body.get("token_endpoint_auth_method", "none"),
        }, status_code=201)

    # ---- 인증 시작 ----

    async def handle_authorize(self, request: Request) -> RedirectResponse | JSONResponse:
        params = dict(request.query_params)

        client_id = params.get("client_id", "")
        client_redirect_uri = params.get("redirect_uri", "")
        client_state = params.get("state", "")
        code_challenge = params.get("code_challenge", "")
        # RFC 7636상 code_challenge_method 생략은 "plain"을 의미한다 — 여기서 누락을
        # "S256"으로 기본값 처리하면 method를 안 보낸 요청을 잘못 수용하게 되므로,
        # 명시적으로 S256을 보낸 요청만 통과시키기 위해 빈 문자열을 기본값으로 둔다.
        code_challenge_method = params.get("code_challenge_method", "")

        registered_client = await self.token_store.get(f"client:{client_id}")
        if not registered_client:
            return JSONResponse(
                {
                    "error": "unauthorized_client",
                    "error_description": "등록되지 않은 client_id입니다.",
                },
                status_code=400,
            )

        if (
            client_redirect_uri not in registered_client.get("redirect_uris", [])
            or client_redirect_uri not in settings.allowed_oauth_redirect_uri_list
        ):
            logger.warning(json.dumps({
                "event": "oauth_authorize_rejected",
                "reason": "redirect_uri_mismatch",
                "client_id": client_id,
            }))
            return JSONResponse(
                {
                    "error": "invalid_request",
                    "error_description": "redirect_uri가 등록된 Claude callback URI와 일치하지 않습니다.",
                },
                status_code=400,
            )

        # PKCE(RFC 7636) 필수화 — code_challenge 없이 발급된 code는 /oauth/token에서
        # code_verifier 대조가 불가능해 PKCE 보호가 전혀 없는 상태로 발급되므로,
        # 애초에 authorize 단계에서 거부한다. AS metadata가 S256만 지원한다고
        # 광고하므로(handle_metadata) 다른 method는 받지 않는다.
        if not code_challenge or code_challenge_method != "S256":
            logger.warning(json.dumps({
                "event": "oauth_authorize_rejected",
                "reason": "missing_or_invalid_code_challenge",
                "client_id": client_id,
            }))
            return JSONResponse(
                {
                    "error": "invalid_request",
                    "error_description": "code_challenge(S256)가 필요합니다.",
                },
                status_code=400,
            )

        internal_state = secrets.token_urlsafe(32)

        # Google에 보내는 redirect_uri를 flow에 저장해 둔다. OAuth 스펙상 token 교환의
        # redirect_uri는 code 발급(authorize) 때 쓴 값과 글자 그대로 같아야 하므로,
        # 교환 단계가 settings를 다시 읽지 않고 이 저장값을 그대로 쓰게 해 일관성을 보장한다.
        # (멀티 파드에서 파드 간 설정이 어긋나도 안전)
        redirect_uri = settings.get_oauth_redirect_uri()

        await self.token_store.save(
            f"flow:{internal_state}",
            {
                "client_redirect_uri": client_redirect_uri,
                "client_id": client_id,
                "client_state": client_state,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "google_redirect_uri": redirect_uri,
                "created_at": time.time(),
            },
            ttl=600,
        )

        google_params = {
            "client_id": settings.google_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(oauth_scopes()),
            "state": internal_state,
            "access_type": "offline",
            "prompt": "consent",
        }
        # 허용 도메인이 설정돼 있으면 계정 선택을 해당 Workspace 도메인으로 유도(힌트).
        # 실제 강제는 콜백의 hd 클레임 검증에서 수행한다.
        if settings.allowed_domain:
            google_params["hd"] = settings.allowed_domain

        return RedirectResponse(
            url=f"{GOOGLE_AUTH_URI}?{urlencode(google_params)}",
            status_code=302,
        )

    # ---- Google OAuth 콜백 (로컬 테스트 시 사용) ----

    async def handle_callback(self, request: Request) -> RedirectResponse | JSONResponse:
        params = dict(request.query_params)

        error = params.get("error")
        if error:
            logger.error(json.dumps({"event": "oauth_error", "error": error}))
            return JSONResponse({"error": f"Google OAuth 오류: {error}"}, status_code=400)

        google_code = params.get("code", "")
        internal_state = params.get("state", "")

        # flow를 원자적으로 소비한다. 콜백이 동시에 두 번 들어와도(브라우저 더블파이어,
        # LB 리트라이) 하나만 flow_data를 받으므로, 같은 Google code를 두 번 교환해
        # invalid_grant가 나는 race를 차단한다. 진 쪽은 여기서 400으로 끝난다.
        flow_data = await self.token_store.pop(f"flow:{internal_state}")
        if not flow_data:
            return JSONResponse({"error": "유효하지 않은 인증 상태입니다."}, status_code=400)

        # authorize 때 Google에 보냈던 redirect_uri를 그대로 사용한다(없으면 settings로 폴백).
        redirect_uri = flow_data.get("google_redirect_uri") or settings.get_oauth_redirect_uri()
        user_email, detail = await self._exchange_and_store_google_tokens(google_code, redirect_uri)
        if not user_email:
            reason = (detail or {}).get("error_description") or (detail or {}).get("error") or "unknown"
            return JSONResponse(
                {"error": "Google 토큰 교환에 실패했습니다.", "detail": reason},
                status_code=502,
            )

        our_auth_code = secrets.token_urlsafe(32)
        await self.token_store.save(
            f"code:{our_auth_code}",
            {
                "user_email": user_email,
                "code_challenge": flow_data["code_challenge"],
                "code_challenge_method": flow_data["code_challenge_method"],
                "created_at": time.time(),
            },
            ttl=600,
        )

        redirect_params = {"code": our_auth_code, "state": flow_data["client_state"]}
        redirect_url = f"{flow_data['client_redirect_uri']}?{urlencode(redirect_params)}"

        logger.info(json.dumps({"event": "oauth_callback_success", "user_email": user_email}))
        return RedirectResponse(url=redirect_url, status_code=302)

    # ---- 토큰 교환 ----

    async def handle_token(self, request: Request) -> JSONResponse:
        body = await request.form()
        grant_type = body.get("grant_type")

        if grant_type == "authorization_code":
            return await self._handle_code_exchange(body)
        elif grant_type == "refresh_token":
            return await self._handle_refresh(body)
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    async def _handle_code_exchange(self, body) -> JSONResponse:
        code = body.get("code", "")
        code_verifier = body.get("code_verifier", "")

        # 자체 인증 코드를 원자적으로 소비(일회용 보장 + 중복 교환 방지).
        code_data = await self.token_store.pop(f"code:{code}")

        if code_data:
            # 자체 인증 코드 — /oauth/callback을 통해 발급된 경우
            return await self._exchange_our_code(code_data, code_verifier)
        else:
            # 우리 code store에 없는 code — 정상 플로우(= /oauth/callback을 거쳐 발급된
            # 자체 code)라면 여기 도달하지 않는다. Google 인증 코드가 직접 들어온
            # 경우이거나 만료/오타 등으로 우리 code를 못 찾은 경우인데, 이 경로는
            # code_verifier를 검증하지 않으므로(PKCE 미적용) 정상적으로는 호출되지
            # 않아야 한다 — 감사 로그로 남겨 재발 시 즉시 감지한다.
            logger.warning(json.dumps({
                "event": "direct_google_code_exchange_attempted",
                "reason": "code_not_found_in_store",
                "code_verifier_present": bool(code_verifier),
            }))
            return await self._exchange_google_code_direct(code, code_verifier)

    async def _exchange_our_code(self, code_data: dict, code_verifier: str) -> JSONResponse:
        if time.time() - code_data["created_at"] > 600:
            return JSONResponse({"error": "invalid_grant", "error_description": "인증 코드가 만료되었습니다."}, status_code=400)

        if code_data.get("code_challenge"):
            expected = (
                base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            if expected != code_data["code_challenge"]:
                return JSONResponse({"error": "invalid_grant", "error_description": "PKCE 검증에 실패했습니다."}, status_code=400)

        return await self._issue_tokens(code_data["user_email"])

    async def _exchange_google_code_direct(self, google_code: str, code_verifier: str) -> JSONResponse:
        """프로덕션 모드: Claude.ai에서 전달받은 Google 인증 코드를 직접 교환."""
        user_email, detail = await self._exchange_and_store_google_tokens(
            google_code, settings.get_oauth_redirect_uri()
        )
        if not user_email:
            reason = (detail or {}).get("error_description") or (detail or {}).get("error") or "unknown"
            return JSONResponse(
                {"error": "invalid_grant", "error_description": f"Google 인증 코드 교환에 실패했습니다: {reason}"},
                status_code=400,
            )

        return await self._issue_tokens(user_email)

    async def _exchange_and_store_google_tokens(
        self, google_code: str, redirect_uri: str
    ) -> tuple[Optional[str], Optional[dict]]:
        """Google 인증 코드를 토큰으로 교환하고 저장한다.

        redirect_uri는 반드시 해당 code를 발급받을 때(authorize) 쓴 값과 동일해야 한다.
        성공 시 (user_email, google_tokens), 실패 시 (None, error_detail)을 반환한다.
        error_detail에는 Google 원본 에러({"error", "error_description"})를 담아
        호출자가 사용자/로그에 사유를 표면화할 수 있게 한다.
        """
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                GOOGLE_TOKEN_URI,
                data={
                    "code": google_code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
        if resp.status_code != 200:
            logger.error(json.dumps({"event": "google_token_exchange_failed", "status": resp.status_code, "body": resp.text}))
            try:
                detail = resp.json()
            except Exception:
                detail = {"error": "google_token_exchange_failed", "error_description": resp.text[:200]}
            return None, detail

        google_tokens = resp.json()

        async with httpx.AsyncClient() as client:
            userinfo_resp = await client.get(
                GOOGLE_USERINFO_URI,
                headers={"Authorization": f"Bearer {google_tokens['access_token']}"},
            )
        if userinfo_resp.status_code != 200:
            logger.error(json.dumps({"event": "userinfo_failed", "status": userinfo_resp.status_code}))
            return None, {"error": "userinfo_failed", "error_description": f"status={userinfo_resp.status_code}"}

        userinfo = userinfo_resp.json()
        user_email = userinfo.get("email", "unknown")

        # 허용 Workspace 도메인 검증 — hd 클레임(권위 도메인)으로 지정 도메인 사용자만 통과.
        # email 접미사 대신 hd를 쓰는 이유: hd는 Google Workspace가 보증하는 도메인 클레임이라
        # 위조가 어렵다. DWD 모드에서는 이 검증이 "누구를 사칭할지"를 결정하는 사실상 유일한
        # 방어선이므로 반드시 통과해야 한다.
        if settings.allowed_domain and userinfo.get("hd") != settings.allowed_domain:
            logger.warning(json.dumps({
                "event": "domain_rejected",
                "user_email": user_email,
                "hd": userinfo.get("hd"),
                "allowed_domain": settings.allowed_domain,
            }))
            return None, {
                "error": "domain_rejected",
                "error_description": f"허용된 Workspace 도메인({settings.allowed_domain}) 사용자만 로그인할 수 있습니다.",
            }

        expires_in = google_tokens.get("expires_in", 3600)
        expiry = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat()

        await self.token_store.save(f"google:{user_email}", {
            "access_token": google_tokens["access_token"],
            "refresh_token": google_tokens.get("refresh_token"),
            "expiry": expiry,
            "authenticated_at": time.time(),
        })

        logger.info(json.dumps({"event": "google_tokens_stored", "user_email": user_email}))
        return user_email, google_tokens

    async def _issue_tokens(self, user_email: str) -> JSONResponse:
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)

        await self.token_store.save(
            f"access:{access_token}",
            {"user_email": user_email, "created_at": time.time()},
            ttl=settings.access_token_ttl_seconds,
        )
        await self.token_store.save(
            f"refresh:{refresh_token}",
            {"user_email": user_email, "created_at": time.time()},
            ttl=settings.refresh_token_ttl_seconds,
        )

        logger.info(json.dumps({"event": "token_issued", "user_email": user_email}))

        return JSONResponse({
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": settings.access_token_ttl_seconds,
            "refresh_token": refresh_token,
        })

    # ---- 토큰 갱신 ----

    async def _handle_refresh(self, body) -> JSONResponse:
        refresh_token = body.get("refresh_token", "")

        refresh_data = await self.token_store.get(f"refresh:{refresh_token}")
        if not refresh_data:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)

        user_email = refresh_data["user_email"]

        # Google access token도 갱신
        google_data = await self.token_store.get(f"google:{user_email}")
        if google_data and google_data.get("refresh_token"):
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    GOOGLE_TOKEN_URI,
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": google_data["refresh_token"],
                        "client_id": settings.google_client_id,
                        "client_secret": settings.google_client_secret,
                    },
                )
            if resp.status_code == 200:
                new_google = resp.json()
                google_data["access_token"] = new_google["access_token"]
                expires_in = new_google.get("expires_in", 3600)
                google_data["expiry"] = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat()
                await self.token_store.save(f"google:{user_email}", google_data)

        new_access_token = secrets.token_urlsafe(32)
        await self.token_store.save(
            f"access:{new_access_token}",
            {"user_email": user_email, "created_at": time.time()},
            ttl=settings.access_token_ttl_seconds,
        )

        return JSONResponse({
            "access_token": new_access_token,
            "token_type": "Bearer",
            "expires_in": settings.access_token_ttl_seconds,
            "refresh_token": refresh_token,
        })

    # ---- 토큰 폐기 ----

    async def handle_revoke(self, request: Request) -> JSONResponse:
        body = await request.form()
        token = body.get("token", "")

        for prefix in ("access", "refresh"):
            data = await self.token_store.get(f"{prefix}:{token}")
            if data:
                await self.token_store.delete(f"{prefix}:{token}")
                logger.info(json.dumps({"event": "token_revoked", "type": prefix, "user_email": data.get("user_email")}))
                return JSONResponse({"status": "revoked"})

        return JSONResponse({"status": "token_not_found"})

    # ---- 요청에서 사용자 조회 ----

    async def get_user_email(self, request: Request) -> Optional[str]:
        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return None

        token = auth_header[7:]
        token_data = await self.token_store.get(f"access:{token}")
        if not token_data:
            return None

        return token_data.get("user_email")

    # ---- 로컬 테스트용: OAuth 인증된 사용자 자동 조회 ----

    async def get_any_authenticated_user(self) -> Optional[str]:
        """토큰 저장소에서 가장 최근 로그인한 사용자 이메일을 반환. (ENV=local 전용)

        find_keys의 순서는 저장소 구현(dict 삽입 순서 / Redis scan_iter)에 의존해
        "최근 로그인"을 보장하지 않으므로, 각 항목의 authenticated_at(로그인 시각)을
        직접 비교해서 진짜 최신 항목을 고른다.
        """
        keys = await self.token_store.find_keys("google:")
        latest_email: Optional[str] = None
        latest_at = -1.0
        for key in keys:
            data = await self.token_store.get(key)
            authenticated_at = (data or {}).get("authenticated_at", 0)
            if authenticated_at > latest_at:
                latest_at = authenticated_at
                latest_email = key.removeprefix("google:")
        return latest_email

    # ---- Google Credentials 조회 ----

    async def get_google_credentials(self, user_email: str) -> Optional[Credentials]:
        google_data = await self.token_store.get(f"google:{user_email}")
        if not google_data:
            return None

        expiry = None
        if google_data.get("expiry"):
            expiry = datetime.fromisoformat(google_data["expiry"]).replace(tzinfo=None)

        creds = Credentials(
            token=google_data["access_token"],
            refresh_token=google_data.get("refresh_token"),
            token_uri=GOOGLE_TOKEN_URI,
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            scopes=oauth_scopes(),
            expiry=expiry,
        )

        if creds.expired and creds.refresh_token:
            try:
                await asyncio.to_thread(creds.refresh, google_auth_requests.Request())
                google_data["access_token"] = creds.token
                if creds.expiry:
                    google_data["expiry"] = creds.expiry.isoformat()
                await self.token_store.save(f"google:{user_email}", google_data)
                logger.info(json.dumps({"event": "google_token_refreshed", "user_email": user_email}))
            except Exception as e:
                logger.error(json.dumps({"event": "google_token_refresh_failed", "user_email": user_email, "error": str(e)}))
                return None

        return creds

    # ---- DWD(Domain-Wide Delegation) Credentials 발급 ----

    def get_dwd_credentials(self, user_email: str) -> Optional[ga_credentials.Credentials]:
        """서비스 계정이 user_email을 위임(impersonate)한 BigQuery credentials를 반환한다.

        저장된 사용자 access/refresh 토큰이 필요 없다 — 호출마다 factory로 새로 파생하며,
        만료 시 위임원이 스스로(또는 IAM API를 통해) JWT를 서명해 갱신하므로
        google_client_secret 기반 refresh 로직(get_google_credentials)과 달리 별도
        갱신 처리가 불필요하다. 이 사용자가 실제로 로그인(신원 확인)했는지는
        auth_middleware가 이 메서드 호출 전에 이미 검증했다는 전제로 동작한다.
        """
        try:
            factory = _get_dwd_credentials_factory()
        except Exception as e:
            logger.error(json.dumps({"event": "dwd_source_credentials_failed", "error": str(e)}))
            return None
        return factory(user_email)
