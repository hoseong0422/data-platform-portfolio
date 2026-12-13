import abc
import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode

import httpx
import redis.asyncio as aioredis
from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from google.auth.transport import requests as google_auth_requests
from google.oauth2.credentials import Credentials

from config import settings

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
    # drive.file: 앱이 생성/오픈한 파일에 한해 쓰기 허용 (create_spreadsheets_document의 공유 드라이브 생성용).
    # 목록/검색은 drive.readonly로 커버되므로 full drive 대신 최소권한 조합 유지.
    "https://www.googleapis.com/auth/drive.file",
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
]

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URI = "https://www.googleapis.com/oauth2/v3/userinfo"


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
        """조회와 삭제를 원자적으로 수행한다."""
        ...


class MemoryTokenStore(TokenStore):
    """인메모리 토큰 저장소. 로컬 단일 인스턴스 전용."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[dict, float | None]] = {}

    async def save(self, key: str, data: dict, ttl: Optional[int] = None) -> None:
        expires_at = time.monotonic() + ttl if ttl is not None else None
        self._store[key] = (data, expires_at)

    def _get_unexpired(self, key: str) -> Optional[dict]:
        entry = self._store.get(key)
        if not entry:
            return None
        data, expires_at = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return None
        return data

    async def get(self, key: str) -> Optional[dict]:
        return self._get_unexpired(key)

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)

    async def pop(self, key: str) -> Optional[dict]:
        data = self._get_unexpired(key)
        if data is not None:
            self._store.pop(key, None)
        return data

    async def find_keys(self, prefix: str) -> list[str]:
        return [key for key in list(self._store) if key.startswith(prefix) and self._get_unexpired(key) is not None]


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

        await self.token_store.save(
            f"flow:{internal_state}",
            {
                "client_redirect_uri": client_redirect_uri,
                "client_id": client_id,
                "client_state": client_state,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "created_at": time.time(),
            },
            ttl=600,
        )

        redirect_uri = settings.get_oauth_redirect_uri()

        google_params = {
            "client_id": settings.google_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": internal_state,
            "access_type": "offline",
            "prompt": "consent",
        }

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

        flow_data = await self.token_store.pop(f"flow:{internal_state}")
        if not flow_data:
            return JSONResponse({"error": "유효하지 않은 인증 상태입니다."}, status_code=400)

        user_email, google_tokens = await self._exchange_and_store_google_tokens(google_code)
        if not user_email:
            return JSONResponse({"error": "Google 토큰 교환에 실패했습니다."}, status_code=502)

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
        user_email, google_tokens = await self._exchange_and_store_google_tokens(google_code)
        if not user_email:
            return JSONResponse({"error": "invalid_grant", "error_description": "Google 인증 코드 교환에 실패했습니다."}, status_code=400)

        return await self._issue_tokens(user_email)

    async def _exchange_and_store_google_tokens(self, google_code: str) -> tuple[Optional[str], Optional[dict]]:
        """Google 인증 코드를 토큰으로 교환하고 저장."""
        redirect_uri = settings.get_oauth_redirect_uri()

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
            return None, None

        google_tokens = resp.json()

        async with httpx.AsyncClient() as client:
            userinfo_resp = await client.get(
                GOOGLE_USERINFO_URI,
                headers={"Authorization": f"Bearer {google_tokens['access_token']}"},
            )
        if userinfo_resp.status_code != 200:
            logger.error(json.dumps({"event": "userinfo_failed", "status": userinfo_resp.status_code}))
            return None, None

        user_email = userinfo_resp.json().get("email", "unknown")

        expires_in = google_tokens.get("expires_in", 3600)
        expiry = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat()

        granted_scope = google_tokens.get("scope", "")

        await self.token_store.save(f"google:{user_email}", {
            "access_token": google_tokens["access_token"],
            "refresh_token": google_tokens.get("refresh_token"),
            "expiry": expiry,
            "scope": granted_scope,
        })

        # 실제 부여된 스코프를 기록 — drive.readonly 누락 시 list_spreadsheets 403 원인 추적용
        missing = [s for s in SCOPES if s.startswith("https://") and s not in granted_scope.split()]
        logger.info(json.dumps({
            "event": "google_tokens_stored",
            "user_email": user_email,
            "granted_scope": granted_scope,
            "missing_scope": missing,
        }, ensure_ascii=False))
        if missing:
            logger.warning(json.dumps({
                "event": "scope_missing",
                "user_email": user_email,
                "missing_scope": missing,
                "hint": "커넥터 재연결 후 동의 화면에서 누락된 권한을 모두 허용해야 합니다.",
            }, ensure_ascii=False))
        return user_email, google_tokens

    async def _issue_tokens(self, user_email: str) -> JSONResponse:
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)

        await self.token_store.save(f"access:{access_token}", {"user_email": user_email, "created_at": time.time()}, ttl=settings.access_token_ttl_seconds)
        await self.token_store.save(f"refresh:{refresh_token}", {"user_email": user_email, "created_at": time.time()}, ttl=settings.refresh_token_ttl_seconds)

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
        await self.token_store.save(f"access:{new_access_token}", {"user_email": user_email, "created_at": time.time()}, ttl=settings.access_token_ttl_seconds)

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
        """토큰 저장소에서 Google 인증이 완료된 사용자 이메일을 반환. (ENV=local 전용)"""
        keys = await self.token_store.find_keys("google:")
        for key in keys:
            email = key.removeprefix("google:")
            return email
        return None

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
