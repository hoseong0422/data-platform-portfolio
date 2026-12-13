"""ContextHub v2 서버. 프로세스 하나가 폴러·job worker·Slack Socket Mode·REST·MCP 를 모두 돌린다.

replicas 1 · Recreate 로만 배포한다: Socket Mode 이벤트는 여러 연결 중 아무 데로나 가고(교차 리뷰 #16),
SQLite 는 단일 writer 다.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

import secrets
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from mcp.server.transport_security import TransportSecuritySettings

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import auth, db, pipeline, store, usage
from .api import router
from .config import settings
from .github import GitHub
from .mcp_server import mcp
from .ui import router as ui_router
from starlette.middleware.sessions import SessionMiddleware

logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("contexthub")

# D-04: 연결 단위 상태 없음, SSE 없이 JSON 응답
# SDK 는 기본으로 Host 가 localhost 일 때만 받는다(DNS rebinding 방어). 도메인 경유 원격 조회(D-37)를 위해
# 공개 도메인을 더한다 — 그 외 Host 는 여전히 421
_PUBLIC_HOST = urlsplit(settings.public_url).netloc
mcp_app = mcp.streamable_http_app(
    streamable_http_path="/mcp", stateless_http=True, json_response=True,
    transport_security=TransportSecuritySettings(
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", _PUBLIC_HOST, f"{_PUBLIC_HOST}:*"],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*",
                         settings.public_url.rstrip("/")],
    ),
)


async def _log_only(rid: int) -> None:
    log.debug("DM 비활성 — revision %s 는 바로 공개됨", rid)


@contextlib.asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    db.connect(settings.db_path)
    store.sync_people(settings.people)
    gh = GitHub()
    application.state.gh = gh       # UI 의 [PR 본문 다시 읽기] 가 같은 클라이언트를 쓴다 (D-52)
    slack = None
    notify = _log_only
    # DM 을 끄면(기본) Slack 에 연결하지 않는다. 토큰은 Secret 에 남겨 두고 후속 기능(요약 DM 등)에서 쓴다
    if settings.dm_enabled and settings.slack_enabled:
        from .slack_app import SlackBridge

        slack = SlackBridge()
        await slack.start()
        notify = slack.notify
    tasks = [asyncio.create_task(pipeline.poll_loop(gh)), asyncio.create_task(pipeline.job_loop(gh, notify))]
    # Slack 스레드 수집 미리보기 (D-41). Socket Mode 가 아니라 Web API 로 하루 한 번 읽으므로 DM 설정과 무관하다
    slack_collect_on = settings.slack_collect_enabled and bool(settings.slack_bot_token)
    if slack_collect_on:
        from . import slack_collect

        tasks.append(asyncio.create_task(slack_collect.collect_loop()))
    async with mcp_app.router.lifespan_context(mcp_app):
        log.info("contexthub ready — repos=%s slack=%s slack_collect=%s", settings.repos, bool(slack), slack_collect_on)
        yield
    for t in tasks:
        t.cancel()
    if slack:
        await slack.stop()
    await gh.aclose()
    db.close()


app = FastAPI(title="ContextHub", version="0.16.0", lifespan=lifespan)


_OPEN_PATHS = {"/healthz"}   # kubelet 프로브는 노드 IP 에서 온다
# 스스로 인증하는 경로: /v1 은 Google ID 토큰(D-31), /ui·/auth 는 Google 로그인 세션(D-33).
# /mcp 는 port-forward(loopback) 이거나 Google ID 토큰이 있어야 한다 (D-37)
_TOKEN_AUTH_PREFIXES = ("/v1/", "/ui", "/auth/")
_MCP_PATHS = {"/mcp", "/mcp/"}
_LOOPBACK = {"127.0.0.1", "::1"}


# 로그인 세션 쿠키. loopback_only 미들웨어보다 나중에 등록해야 바깥쪽에서 먼저 세션을 연다
@app.middleware("http")
async def loopback_only(request: Request, call_next):  # noqa: ANN001
    """port-forward 외 경로를 막는다. port-forward 연결은 파드 안에서 127.0.0.1 로 들어오고,
    다른 파드·노드에서 온 요청은 파드·노드 IP 로 들어온다 (2026-10-30 실측)."""
    path = request.url.path
    if settings.loopback_only and path not in _OPEN_PATHS and not path.startswith(_TOKEN_AUTH_PREFIXES):
        host = request.client.host if request.client else ""
        if host not in _LOOPBACK:
            if path in _MCP_PATHS:
                return await _mcp_token_gate(request, call_next)
            return JSONResponse({"error": "kubectl port-forward 로만 접근할 수 있다"}, status_code=403)
    return await call_next(request)


async def _mcp_token_gate(request: Request, call_next):  # noqa: ANN001
    """원격 MCP 조회 — client/hooks/mcp_proxy.py 가 붙인 Google ID 토큰으로 회사 계정만 들인다.
    공개키 조회가 블로킹이라 스레드에서 검증한다."""
    authz = request.headers.get("authorization", "")
    if not authz.lower().startswith("bearer "):
        return JSONResponse({"error": "Authorization: Bearer <Google ID 토큰> 이 필요하다 (make hook-install)"},
                            status_code=401)
    try:
        email = await run_in_threadpool(auth.verify_reader, authz.split(" ", 1)[1].strip())
    except auth.AuthError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    # 조회 기록에 누가 찾았는지 남긴다 (D-42). call_next 가 띄우는 처리는 이 컨텍스트를 복사해 받는다
    token = usage.current_user.set(email)
    try:
        return await call_next(request)
    finally:
        usage.current_user.reset(token)


app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret or secrets.token_urlsafe(32),   # 비어 있으면 UI 가 꺼진다 (ui_enabled)
    session_cookie="contexthub_session",
    max_age=12 * 3600,
    same_site="lax",
    https_only=settings.public_url.startswith("https://"),
)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(router)
app.include_router(ui_router)
# REST 라우트를 먼저 등록해야 /v1, /healthz 가 MCP 앱에 가려지지 않는다
app.mount("/", mcp_app)


def main() -> None:  # pragma: no cover
    import uvicorn

    uvicorn.run("contexthub.app:app", host=settings.host, port=settings.port, log_level=settings.log_level.lower())
