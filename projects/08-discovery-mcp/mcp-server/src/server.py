"""Discovery MCP — HTTP 멀티유저 서버 (Q-Z).

FastAPI + fastmcp `http_app()` (streamable HTTP, stateless) 구조.
bigquery-mcp/src/server.py 의 인증 미들웨어/OAuth 라우트/감사 로깅 패턴을 이식하되,
discovery 는 fastmcp 4.x(mcp 2.x 기반)를 쓰므로 도구 감사 로깅은 fastmcp Middleware(on_call_tool)로 처리한다.

실행:
    로컬:  uv run uvicorn server:app --app-dir src --port 8080
    배포:  uvicorn server:app --host 0.0.0.0 --port 8080 --app-dir /app/src

stdio 로컬 모드(개인 Claude Desktop)는 src/dashboards/app.py 가 별도 entry 로 유지된다.
"""
import json
import logging
import os
import socket
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Optional

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastmcp.server.middleware import Middleware, MiddlewareContext

import audit_publisher
from auth import OAuthHandler, create_token_store
from config import settings
from context import current_client_ip, current_google_creds, current_user_email

logging.basicConfig(
    level=logging.INFO,
    format='{"time":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","message":%(message)s}',
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# access log 필터 — health check 노이즈 제거
# ---------------------------------------------------------------------------


class HealthCheckLogFilter(logging.Filter):
    """uvicorn access log에서 /health 요청만 제외한다.

    LB(GCLB) health check + kubelet probe + Docker HEALTHCHECK가 수 초 간격으로
    /health를 호출해 access log의 대부분을 차지하지만 감사 가치가 없다.
    uvicorn `--no-access-log`로 전체를 끄면 /mcp·/oauth 접속기록까지 사라져
    「MCP 로깅 기준」(접속기록 5개 항목)을 위반하므로 경로 단위로만 걸러낸다.

    uvicorn access 레코드의 args = (client_addr, method, full_path, http_version, status)
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            return str(args[2]).split("?")[0] != "/health"
        return True


# uvicorn CLI는 앱을 import하기 전에 dictConfig를 적용하고, dictConfig는 기존
# 필터를 제거하지 않으므로 여기서 붙인 필터가 그대로 유지된다.
logging.getLogger("uvicorn.access").addFilter(HealthCheckLogFilter())


# ---------------------------------------------------------------------------
# 감사 로그 공통 메타 — 「MCP 로깅 기준」 접속기록 5개 항목 보강
# ---------------------------------------------------------------------------

SERVICE_NAME = "discovery-mcp"

# k8s는 컨테이너 hostname을 파드 이름으로 설정하므로 Downward API 주입이 필요 없다.
# (replicas를 늘렸을 때 어느 replica가 처리했는지 구분하는 단서)
POD_NAME = os.environ.get("HOSTNAME") or socket.gethostname()

# KST 고정 offset — 한국은 DST가 없어 항상 +09:00.
# zoneinfo("Asia/Seoul")은 slim 이미지에 tzdata가 없으면 실패하므로 쓰지 않는다.
KST = timezone(timedelta(hours=9), "KST")


# 한 도구 호출의 tool_call → tool_result를 잇는 id. ContextVar이므로 요청(async task)
# 마다 격리되어 동시 요청끼리 섞이지 않는다. `_audit`이 심고 `_audit_result`가 읽는다 —
# 도구 본문은 이 값을 몰라도 된다(호출부 수정 불필요).
current_call_id: ContextVar[Optional[str]] = ContextVar("current_call_id", default=None)


def _audit_meta(event: str) -> dict:
    """감사 레코드의 공통 선행 필드를 만든다.

    로그 포맷의 `time`/`logger`는 message 밖에 있어, 감사 이벤트를 Kafka 등으로
    발행할 때 payload(= message 본문)에 포함되지 않는다. 따라서 접속기록에 필요한
    시각과 서비스 식별자를 레코드 안에 자립적으로 넣는다.

    - timestamp: 접속기록 ② 접속 일시. KST(+09:00) — 로그 포맷의 `time`은 컨테이너
                 TZ가 UTC라 UTC로 찍히므로 두 값은 9시간 차가 난다(offset으로 구분)
    - service  : 3개 MCP가 같은 레코드 스키마와 같은 logger 이름("server")을 쓰므로,
                 이 필드가 없으면 수집 후 어느 MCP인지 구분할 수 없다
    - pod      : 처리한 replica 식별. 수집기가 붙여주는 k8s 메타에 의존하지 않는다
    - event_id : 레코드 1건의 고유 id. 발행이 at-least-once일 때 적재측 dedup 키
    - correlation_id: 도구 호출 1건의 id. `tool_call`이 새로 만들고 `tool_result`가
                 이어받아 같은 값을 갖는다 — 이것으로 "어느 결과가 어느 호출의 것인가"가
                 확정된다(같은 사용자가 같은 도구를 연속 호출해도 짝이 섞이지 않는다).
                 Kafka partition key로도 쓰므로 한 호출의 call/result가 같은 파티션에
                 들어가 순서가 보장된다. `tool_call`이 선행하지 않는 이벤트(auth_failed)는
                 자기 event_id를 쓴다 — key가 null이 되지 않게 하려는 것.
    """
    event_id = str(uuid.uuid4())
    if event == "tool_call":
        correlation_id = event_id
        current_call_id.set(correlation_id)
    elif event == "tool_result":
        correlation_id = current_call_id.get() or event_id
    else:
        # tool_call/tool_result 짝이 아닌 이벤트(auth_failed 등)는 그 자체가 단위다.
        # ContextVar를 읽지 않는다 — 같은 컨텍스트에 남아 있을 수 있는 이전 도구 호출의
        # 값을 물려받으면 적재측이 무관한 레코드를 한 호출로 묶는다.
        correlation_id = event_id
    return {
        "event": event,
        "event_id": event_id,
        "correlation_id": correlation_id,
        "timestamp": datetime.now(KST).isoformat(),
        "service": SERVICE_NAME,
        "pod": POD_NAME,
    }


# ---------------------------------------------------------------------------
# 전역 인스턴스
# ---------------------------------------------------------------------------

token_store = create_token_store()
oauth_handler = OAuthHandler(token_store)

# ---------------------------------------------------------------------------
# 감사 로깅 — 개인정보 접속기록 5개 항목 충족 (root CLAUDE.md 「MCP 로깅 기준」)
#   1) 식별자(user)  2) 접속 일시(레코드 안 timestamp — _audit_meta)  3) 접속지(ip)
#   4) 처리 대상(target: 도구 인자 — asset_id/query 등)  5) 수행업무(tool/action)
# ---------------------------------------------------------------------------

# 수행업무 분류 — discovery 도구는 전부 카탈로그 읽기 전용.
# dashboards/pages/* 에 등록된 도구 전체를 여기 담아야 한다. 빠지면 접속기록 ⑤(수행업무)가
# "unknown" 으로 기록된다 — 페이지 모듈에 도구를 추가하면 이 표도 같이 갱신할 것.
TOOL_ACTION = {
    "discovery_search": "read",
    "discovery_get_asset": "read",
    "discovery_lineage": "read",
    "discovery_recent_changes": "read",
    "discovery_who_uses": "read",
    "discovery_cost_top": "read",
    "discovery_staleness": "read",
    "discovery_pii_candidates": "read",
    "discovery_overview": "read",
    "discovery_list_containers": "read",
    "discovery_list_tables": "read",
    "discovery_asset_detail": "read",
    "discovery_ingestion_info": "read",
    "discovery_ingestion_jobs": "read",
    "discovery_scheduled_queries": "read",
    "discovery_scheduled_query_detail": "read",
}


class AuditMiddleware(Middleware):
    """모든 MCP 도구 호출에 tool_call/tool_result 감사 로그를 남긴다.

    bigquery-mcp 는 각 도구 본문에서 _audit 를 호출하지만, discovery 도구는
    dashboards/pages/* 에 분산돼 있어 fastmcp Middleware 로 중앙 처리한다.
    """

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        tool = context.message.name
        args = context.message.arguments or {}
        record = _audit_meta("tool_call")
        record.update({
            "tool": tool,
            "action": TOOL_ACTION.get(tool, "unknown"),
            "user": current_user_email.get(),
            "ip": current_client_ip.get(),
        })
        # 처리 대상(접속기록 ④) = 도구 인자 전체 (asset_id, query 등)
        record.update({k: v for k, v in args.items() if v is not None})
        logger.info(json.dumps(record, ensure_ascii=False, default=str))
        audit_publisher.publish(record)

        result_record = _audit_meta("tool_result")
        result_record.update({
            "tool": tool,
            "action": TOOL_ACTION.get(tool, "unknown"),
            "user": current_user_email.get(),
            "ip": current_client_ip.get(),
        })
        try:
            result = await call_next(context)
        except Exception as e:
            result_record["status"] = "error"
            result_record["reason"] = str(e)
            logger.info(json.dumps(result_record, ensure_ascii=False, default=str))
            audit_publisher.publish(result_record)
            raise
        result_record["status"] = "success"
        logger.info(json.dumps(result_record, ensure_ascii=False, default=str))
        audit_publisher.publish(result_record)
        return result


# ---------------------------------------------------------------------------
# MCP 서버 — 도구 등록 후 HTTP app 생성
# ---------------------------------------------------------------------------

from dashboards.server import mcp  # noqa: E402

# 페이지 모듈 import 시 각 모듈이 @mcp.tool 로 자기 등록
from dashboards import pages  # noqa: E402, F401

mcp.add_middleware(AuditMiddleware())

# stateless: 멀티 파드(replicas≥2)에서 세션 고정(sticky session) 없이 동작하도록 함.
# discovery 도구는 호출 간 상태가 없어 stateless 로 충분하다.
mcp_http_app = mcp.http_app(stateless_http=True)


@asynccontextmanager
async def lifespan(app):
    # 기동 시 실제 로드된 설정을 1회 로깅한다. get_oauth_redirect_uri() 호출은
    # OAUTH_REDIRECT_URI 미설정 + production이면 RuntimeError를 던지므로(fail-fast),
    # 여기서 호출해 두면 잘못된 설정이 첫 OAuth 요청이 아니라 기동 시점에 바로 드러난다.
    # (시크릿/토큰은 절대 남기지 않는다 — client_id는 존재 여부만)
    logger.info(json.dumps({
        "event": "server_config",
        "env": settings.env,
        "port": settings.port,
        "oauth_redirect_uri": settings.get_oauth_redirect_uri(),
        "token_store_type": settings.token_store_type,
        "auth_mode": settings.auth_mode,
        "allowed_domain": settings.allowed_domain,
        "google_client_id_set": bool(settings.google_client_id),
        # 감사 이벤트 Kafka 발행 여부 — 켜져 있는데 로그에 audit_publish_failed가
        # 쌓이면 발행 경로 문제이고, 꺼져 있으면 stdout 수집만 동작한다.
        "kafka_audit_enabled": settings.kafka_audit_enabled,
        "kafka_rest_topic": settings.kafka_rest_topic if settings.kafka_audit_enabled else None,
    }, ensure_ascii=False))
    try:
        async with mcp_http_app.lifespan(app):
            yield
    finally:
        # 종료 시 미완료 발행을 짧게 기다린다(유실분은 stdout 로그로 남아 있다).
        await audit_publisher.aclose()


# ---------------------------------------------------------------------------
# FastAPI 앱
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Discovery MCP Server",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# 인증 미들웨어
# ---------------------------------------------------------------------------


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if request.url.path.startswith("/mcp"):
        # Bearer 토큰으로 사용자 조회
        email = await oauth_handler.get_user_email(request)

        # ENV=local이고 토큰이 없으면 OAuth 인증된 사용자 중 가장 최근 사용자 자동 사용
        if not email and settings.env == "local":
            email = await oauth_handler.get_any_authenticated_user()

        if not email:
            # RFC 9728 §5.1 — 401에 Protected Resource Metadata 위치를 안내해야
            # MCP 커넥터가 OAuth 디스커버리를 시작할 수 있다. (없으면 연결 단계에서 멈춤)
            base_url = str(request.base_url).rstrip("/")
            return JSONResponse(
                {"error": "unauthorized", "message": "인증이 필요합니다. OAuth 인증을 먼저 완료해 주세요."},
                status_code=401,
                headers={
                    "WWW-Authenticate": (
                        f'Bearer resource_metadata="{base_url}/.well-known/oauth-protected-resource"'
                    )
                },
            )

        if settings.auth_mode == "service_account":
            # SA 모드: 신원(@example.com)은 위 OAuth 로 이미 확정. BQ 자격증명은 비워 두어
            # discovery/client.py 가 ADC(Workload Identity SA)로 폴백하게 한다.
            creds = None
        else:
            # OAuth 모드: 사용자 Google Credentials 로 per-user IAM 기반 BQ Client 생성.
            # discovery/client.py 가 ContextVar 로 읽는다.
            creds = await oauth_handler.get_google_credentials(email)
            if not creds and settings.env != "local":
                # 프로덕션에서 Google 토큰 유실(예: Redis flush) 시 재인증 유도
                return JSONResponse(
                    {"error": "unauthorized", "message": "Google 인증 정보가 만료되었습니다. 다시 로그인해 주세요."},
                    status_code=401,
                )

        # 접속지 정보: 프록시(LB/Ingress) 뒤면 X-Forwarded-For의 첫 IP, 아니면 직접 연결 IP
        fwd = request.headers.get("x-forwarded-for")
        client_ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else None)

        token = current_user_email.set(email)
        ip_token = current_client_ip.set(client_ip)
        creds_token = current_google_creds.set(creds)
        try:
            response = await call_next(request)
        finally:
            current_user_email.reset(token)
            current_client_ip.reset(ip_token)
            current_google_creds.reset(creds_token)
        return response
    return await call_next(request)


# ---------------------------------------------------------------------------
# OAuth 엔드포인트
# ---------------------------------------------------------------------------


@app.get("/.well-known/oauth-authorization-server")
async def oauth_metadata(request: Request):
    return await oauth_handler.handle_metadata(request)


# RFC 9728 Protected Resource Metadata — MCP 커넥터 OAuth 디스커버리 진입점.
# 루트 경로와 path-suffixed(/mcp) 변형 모두 등록 (클라이언트별 프로빙 경로 차이 대응).
@app.get("/.well-known/oauth-protected-resource")
@app.get("/.well-known/oauth-protected-resource/mcp")
async def oauth_protected_resource(request: Request):
    return await oauth_handler.handle_protected_resource(request)


@app.post("/oauth/register")
async def oauth_register(request: Request):
    return await oauth_handler.handle_register(request)


@app.get("/oauth/authorize")
async def oauth_authorize(request: Request):
    return await oauth_handler.handle_authorize(request)


@app.get("/oauth/callback")
async def oauth_callback(request: Request):
    return await oauth_handler.handle_callback(request)


@app.post("/oauth/token")
async def oauth_token(request: Request):
    return await oauth_handler.handle_token(request)


@app.post("/oauth/revoke")
async def oauth_revoke(request: Request):
    return await oauth_handler.handle_revoke(request)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/oauth/test-callback")
async def oauth_test_callback(request: Request):
    """로컬 테스트용: 인증 완료 후 발급된 코드를 화면에 표시.

    인증 코드와 토큰 교환 명령은 로컬(ENV=local)에서만 노출한다.
    배포 환경에서는 성공 문구만 반환해 코드 유출을 방지한다.
    """
    if settings.env != "local":
        return JSONResponse({"message": "인증 성공!"})
    params = dict(request.query_params)
    code = params.get("code", "")
    state = params.get("state", "")
    return JSONResponse({
        "message": "인증 성공! 아래 curl 명령으로 토큰을 교환하세요.",
        "code": code,
        "state": state,
        "next_step": f'curl -X POST http://localhost:{settings.port}/oauth/token -d "grant_type=authorization_code&code={code}&code_verifier={state}"',
    })


# ---------------------------------------------------------------------------
# MCP Streamable HTTP 마운트 — http_app() 은 내부적으로 /mcp 라우트를 가지므로 루트에 마운트
# ---------------------------------------------------------------------------

app.mount("/", mcp_http_app)

# ---------------------------------------------------------------------------
# 메인
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # proxy_headers/forwarded_allow_ips: 프록시(LB/Istio) 뒤에서 X-Forwarded-Proto를 신뢰해
    # request.base_url이 https로 잡히도록 함 (OAuth 메타데이터 issuer 스킴 교정). Dockerfile CMD와 동일.
    uvicorn.run(app, host="0.0.0.0", port=settings.port, proxy_headers=True, forwarded_allow_ips="*")
