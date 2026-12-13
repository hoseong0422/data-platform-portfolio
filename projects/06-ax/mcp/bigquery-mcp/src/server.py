import json
import logging
import os
import socket
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
import uvicorn

from config import settings
from auth import OAuthHandler, create_token_store
from bigquery_client import JOB_ID_KEY, JOB_LOCATION_KEY, BigQueryClient
import audit_publisher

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

SERVICE_NAME = "bigquery-mcp"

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

current_user_email: ContextVar[Optional[str]] = ContextVar("current_user_email", default=None)
current_client_ip: ContextVar[Optional[str]] = ContextVar("current_client_ip", default=None)

token_store = create_token_store()
oauth_handler = OAuthHandler(token_store)
bq_client = BigQueryClient()

# ---------------------------------------------------------------------------
# MCP 서버
# ---------------------------------------------------------------------------

# DNS rebinding 방어 — MCP SDK는 기본적으로 localhost Host만 허용하므로,
# 프록시(LB/Istio) 뒤 공개 도메인은 ALLOWED_HOSTS env로 허용 목록에 추가해야 함.
# (미적용 시 /mcp 요청이 "Invalid Host header" → 421 Misdirected Request 로 거부됨)
_default_hosts = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*"]
_transport_security = TransportSecuritySettings(
    allowed_hosts=_default_hosts + settings.allowed_hosts_list,
)
# stateless_http: 멀티 파드(replicas>=2)에서 세션 고정(sticky session) 없이 동작하게 한다.
# 기본값(False)은 StreamableHTTPSessionManager가 세션을 파드 로컬 메모리에 보관하므로,
# Mcp-Session-Id가 발급한 파드와 다른 파드로 라우팅되면 세션을 못 찾아 요청이 거부된다.
# 토큰을 Redis로 공유해도 이 문제는 해결되지 않는다(MCP 세션은 Redis에 없음).
# 이 서버의 도구는 모두 요청-응답 무상태라 stateless 로 충분하다.
# mcp 2.x 부터 stateless_http / transport_security 는 MCPServer 생성자가 아니라
# streamable_http_app() 인자다(생성자에 넘기면 TypeError).
mcp = MCPServer("bigquery")

# session manager 초기화를 위해 Starlette 앱을 먼저 생성
mcp_http_app = mcp.streamable_http_app(stateless_http=True, transport_security=_transport_security)


@asynccontextmanager
async def lifespan(app):
    # 기동 시 실제 로드된 설정을 1회 로깅한다. 커넥터 연결 실패 진단 시
    # "이 파드가 어떤 ALLOWED_HOSTS/redirect_uri/env로 떴는가"를 즉시 확인하기 위함.
    # (시크릿/토큰은 절대 남기지 않는다 — client_id는 존재 여부만)
    logger.info(json.dumps({
        "event": "server_config",
        "env": settings.env,
        "port": settings.port,
        "allowed_hosts": _default_hosts + settings.allowed_hosts_list,
        "oauth_redirect_uri": settings.get_oauth_redirect_uri(),
        "token_store_type": settings.token_store_type,
        # 파드마다 서로 다른 prefix로 떠 있으면 로그인이 파드 간에 공유되지 않으므로,
        # 기동 로그에 남겨 배포 시 값 불일치를 즉시 확인할 수 있게 한다.
        "redis_key_prefix": settings.redis_key_prefix,
        "allowed_projects": settings.allowed_projects(),
        "google_client_id_set": bool(settings.google_client_id),
        "auth_mode": settings.auth_mode,
        "allowed_domain": settings.allowed_domain,
        "dwd_key_configured": bool(settings.dwd_service_account_key_json),
        "dwd_target_principal_configured": bool(settings.dwd_target_principal),
        # 감사 이벤트 Kafka 발행 여부 — 켜져 있는데 로그에 audit_publish_failed가
        # 쌓이면 발행 경로 문제이고, 꺼져 있으면 stdout 수집만 동작한다.
        "kafka_audit_enabled": settings.kafka_audit_enabled,
        "kafka_rest_topic": settings.kafka_rest_topic if settings.kafka_audit_enabled else None,
    }, ensure_ascii=False))
    try:
        async with mcp.session_manager.run():
            yield
    finally:
        # 종료 시 미완료 발행을 짧게 기다린다(유실분은 stdout 로그로 남아 있다).
        await audit_publisher.aclose()


# ---------------------------------------------------------------------------
# FastAPI 앱
# ---------------------------------------------------------------------------

app = FastAPI(title="BigQuery MCP Server", docs_url=None, redoc_url=None, lifespan=lifespan)

# ---------------------------------------------------------------------------
# 연결 진단 로깅 — 커넥터 연결 단계(메타데이터→DCR→authorize→token→/mcp) 실패 원인 추적용
# ---------------------------------------------------------------------------

# 진단 로깅 대상 경로 (연결 핸드셰이크에 관여하는 엔드포인트)
_DIAG_PREFIXES = ("/mcp", "/oauth", "/.well-known")


def _diag_headers(request: Request) -> dict:
    """연결 진단에 필요한 요청 메타데이터를 추출한다. (토큰 원문은 절대 남기지 않음)

    - host / x-forwarded-* : 421 Invalid Host header, issuer 스킴 오류 진단
    - authorization 존재 여부 : 401 unauthorized 원인 구분
    - mcp-session-id / mcp-protocol-version : 세션 초기화 단계 추적
    - accept : 406 Not Acceptable (Streamable HTTP는 json+event-stream 모두 요구) 진단
    """
    h = request.headers
    return {
        "method": request.method,
        "path": request.url.path,
        "host": h.get("host"),
        "xf_for": h.get("x-forwarded-for"),
        "xf_proto": h.get("x-forwarded-proto"),
        "xf_host": h.get("x-forwarded-host"),
        "auth_present": h.get("authorization", "").startswith("Bearer "),
        "mcp_session_id": h.get("mcp-session-id"),
        "mcp_protocol_version": h.get("mcp-protocol-version"),
        "accept": h.get("accept"),
        "user_agent": h.get("user-agent"),
    }


# NOTE: Starlette은 "나중에 등록된 미들웨어가 가장 바깥"이다.
# diag_logging_middleware가 auth_middleware의 401 응답까지 포착하려면 diag가
# 바깥(=나중 등록)이어야 하므로, auth_middleware를 먼저 등록하고 diag를 뒤에 등록한다.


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
            # 401 원인 구분: Bearer 헤더 자체가 없는지 vs 토큰이 저장소에 없는지(만료/폐기/타파드)
            has_bearer = request.headers.get("authorization", "").startswith("Bearer ")
            reason = "invalid_or_expired_token" if has_bearer else "no_bearer_header"
            auth_record = _audit_meta("auth_failed")
            auth_record.update({
                "path": request.url.path,
                "reason": reason,
                "host": request.headers.get("host"),
            })
            logger.warning(json.dumps(auth_record, ensure_ascii=False))
            audit_publisher.publish(auth_record)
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
        # 접속지 정보: 프록시(LB/Ingress) 뒤면 X-Forwarded-For의 첫 IP, 아니면 직접 연결 IP
        fwd = request.headers.get("x-forwarded-for")
        client_ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else None)

        token = current_user_email.set(email)
        ip_token = current_client_ip.set(client_ip)
        try:
            response = await call_next(request)
        finally:
            current_user_email.reset(token)
            current_client_ip.reset(ip_token)
        return response
    return await call_next(request)


@app.middleware("http")
async def diag_logging_middleware(request: Request, call_next):
    """연결 핸드셰이크 경로의 요청/응답을 구조화 로깅한다.

    가장 바깥 미들웨어로 동작하여 auth_middleware의 401, 마운트된 MCP 앱의
    421(Invalid Host)/406(Accept) 등 모든 응답 상태를 표면화한다.
    """
    if not request.url.path.startswith(_DIAG_PREFIXES):
        return await call_next(request)

    diag = _diag_headers(request)
    logger.info(json.dumps({"event": "http_request", **diag}, ensure_ascii=False))

    start = time.monotonic()
    try:
        response = await call_next(request)
    except Exception as e:
        logger.error(json.dumps({
            "event": "http_exception",
            "path": diag["path"],
            "error": str(e),
            "traceback": traceback.format_exc(),
        }, ensure_ascii=False))
        raise

    duration_ms = round((time.monotonic() - start) * 1000, 1)
    record = {
        "event": "http_response",
        "method": diag["method"],
        "path": diag["path"],
        "status": response.status_code,
        "host": diag["host"],
        "duration_ms": duration_ms,
    }
    # 4xx/5xx는 연결 실패 후보이므로 진단 헤더를 함께 남겨 원인 분석을 돕는다.
    if response.status_code >= 400:
        record["xf_proto"] = diag["xf_proto"]
        record["xf_host"] = diag["xf_host"]
        record["auth_present"] = diag["auth_present"]
        record["accept"] = diag["accept"]
    logger.info(json.dumps(record, ensure_ascii=False))
    return response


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
# 헬퍼
# ---------------------------------------------------------------------------


async def _get_credentials():
    email = current_user_email.get()
    if not email:
        raise ValueError("인증이 필요합니다. OAuth 인증을 먼저 완료해 주세요.")

    if settings.auth_mode == "dwd":
        # DWD 모드: 로그인은 신원 확인용일 뿐, BQ 자격증명은 서비스 계정이 이 사용자를
        # 위임(impersonate)해서 매번 새로 파생한다 — 저장된 사용자 토큰을 조회하지 않는다.
        creds = oauth_handler.get_dwd_credentials(email)
        if not creds:
            raise ValueError("서비스 계정 위임(DWD) 자격증명을 생성할 수 없습니다. 서버 설정을 확인해 주세요.")
        return email, creds

    creds = await oauth_handler.get_google_credentials(email)
    if not creds:
        raise ValueError("Google 인증 정보를 찾을 수 없습니다. 다시 로그인해 주세요.")
    return email, creds


def _dumps(result: dict) -> str:
    # BigQuery 결과에는 datetime/Decimal/bytes 등이 포함될 수 있어 default=str로 직렬화
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)


# ---------------------------------------------------------------------------
# 감사 로깅 — 개인정보 접속기록 5개 항목 충족
#   1) 식별자(user)  2) 접속 일시(로그 포맷 time)  3) 접속지(ip)
#   4) 처리 대상(target: project/dataset/table/query)  5) 수행업무(tool/action)
# ---------------------------------------------------------------------------

# 수행업무 분류 (BigQuery MCP는 전부 읽기 전용)
TOOL_ACTION = {
    "list_dataset_ids": "read",
    "get_dataset_info": "read",
    "list_table_ids": "read",
    "get_table_info": "read",
    "execute_sql": "query",
}


def _audit(tool: str, email: str, action: Optional[str] = None, **target):
    """도구 호출을 접속기록 기준에 맞춰 구조화 로깅한다. None 값 target은 생략.

    action을 넘기면 TOOL_ACTION 기본값 대신 그 값을 기록한다 — 같은 도구가
    수행업무를 나누는 경우(execute_sql의 dry-run 사전 검사 vs 실제 조회) 구분용.
    """
    record = _audit_meta("tool_call")
    record.update({
        "tool": tool,
        "action": action or TOOL_ACTION.get(tool, "unknown"),
        "user": email,
        "ip": current_client_ip.get(),
    })
    record.update({k: v for k, v in target.items() if v is not None})
    logger.info(json.dumps(record, ensure_ascii=False))
    audit_publisher.publish(record)


def _audit_result(tool: str, email: str, result: dict, action: Optional[str] = None, **extra):
    """도구 실행 결과(성공/정책 거부/오류)를 로깅한다.

    bigquery_client가 오류 dict에 넣는 내부 마커 `_status`(denied|error)를 꺼내
    status로 기록하고, 사용자 응답에 노출되지 않도록 result에서 제거한다.
    """
    status = result.pop("_status", None) if isinstance(result, dict) else None
    # execute_sql 이 실제 실행 잡을 만들었으면 job_id/location 을 기록한다(성공, 오류 모두).
    # INFORMATION_SCHEMA.JOBS* 와 감사 로그를 잇는 키다. 사용자 응답에는 노출하지 않는다.
    job_id = result.pop(JOB_ID_KEY, None) if isinstance(result, dict) else None
    job_location = result.pop(JOB_LOCATION_KEY, None) if isinstance(result, dict) else None
    record = _audit_meta("tool_result")
    record.update({
        "tool": tool,
        "action": action or TOOL_ACTION.get(tool, "unknown"),
        "user": email,
        "ip": current_client_ip.get(),
    })
    if isinstance(result, dict) and "error" in result:
        record["status"] = status or "error"
        record["reason"] = result["error"]
    else:
        record["status"] = "success"
    if job_id:
        record["job_id"] = job_id
        record["location"] = job_location
    record.update({k: v for k, v in extra.items() if v is not None})
    logger.info(json.dumps(record, ensure_ascii=False))
    audit_publisher.publish(record)


# ---------------------------------------------------------------------------
# MCP 툴
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_dataset_ids(project_id: str = "") -> str:
    """지정한 GCP 프로젝트 내에서 접근 가능한 BigQuery 데이터셋 ID 목록을 조회합니다.

    Args:
        project_id: GCP 프로젝트 ID. 비우면 허용된 기본 프로젝트를 사용합니다.
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return _dumps({"error": str(e)})

    project_id = project_id or settings.default_project()
    _audit("list_dataset_ids", email, project=project_id)
    result = await bq_client.list_dataset_ids(creds, project_id)
    _audit_result("list_dataset_ids", email, result, project=project_id)
    return _dumps(result)


@mcp.tool()
async def get_dataset_info(dataset_id: str, project_id: str = "") -> str:
    """BigQuery 데이터셋의 메타데이터(리전, 설명, 라벨 등)를 조회합니다.

    Args:
        dataset_id: 데이터셋 ID
        project_id: GCP 프로젝트 ID. 비우면 허용된 기본 프로젝트를 사용합니다.
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return _dumps({"error": str(e)})

    project_id = project_id or settings.default_project()
    _audit("get_dataset_info", email, project=project_id, dataset=dataset_id)
    result = await bq_client.get_dataset_info(creds, project_id, dataset_id)
    _audit_result("get_dataset_info", email, result, project=project_id, dataset=dataset_id)
    return _dumps(result)


@mcp.tool()
async def list_table_ids(dataset_id: str, project_id: str = "") -> str:
    """BigQuery 데이터셋 내 테이블/뷰 ID 목록을 조회합니다.

    Args:
        dataset_id: 데이터셋 ID
        project_id: GCP 프로젝트 ID. 비우면 허용된 기본 프로젝트를 사용합니다.
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return _dumps({"error": str(e)})

    project_id = project_id or settings.default_project()
    _audit("list_table_ids", email, project=project_id, dataset=dataset_id)
    result = await bq_client.list_table_ids(creds, project_id, dataset_id)
    _audit_result("list_table_ids", email, result, project=project_id, dataset=dataset_id)
    return _dumps(result)


@mcp.tool()
async def get_table_info(dataset_id: str, table_id: str, project_id: str = "") -> str:
    """BigQuery 테이블/뷰의 스키마 및 메타데이터(행 수, 파티셔닝, 클러스터링 등)를 조회합니다.

    Args:
        dataset_id: 데이터셋 ID
        table_id: 테이블 또는 뷰 ID
        project_id: GCP 프로젝트 ID. 비우면 허용된 기본 프로젝트를 사용합니다.
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return _dumps({"error": str(e)})

    project_id = project_id or settings.default_project()
    _audit("get_table_info", email, project=project_id, dataset=dataset_id, table=table_id)
    result = await bq_client.get_table_info(creds, project_id, dataset_id, table_id)
    _audit_result("get_table_info", email, result, project=project_id, dataset=dataset_id, table=table_id)
    return _dumps(result)


@mcp.tool()
async def execute_sql(query: str, project_id: str = "", max_rows: int = 0, dry_run: bool = False) -> str:
    """BigQuery에 SELECT 쿼리를 실행하고 결과를 반환합니다. (읽기 전용)

    실행 전 dry-run으로 쿼리 유형(SELECT만 허용)과 참조 테이블의 프로젝트/데이터셋이
    허용 목록에 있는지 검증합니다. 데이터셋 단위 접근 권한은 사용자 본인의 BigQuery
    IAM 권한으로 강제됩니다.

    `dry_run=True`면 쿼리를 실행하지 않고 사전 검사 결과만 반환합니다 — 예상 스캔량
    (`total_bytes_processed`/`total_bytes_human`), 온디맨드 기준 예상 비용
    (`estimated_cost_usd`), 참조 테이블 목록, 결과 스키마. 스캔량이 큰 테이블을 다룰 때
    비용을 먼저 확인하거나, 쿼리가 유효한지(컬럼명·문법·허용 범위) 실행 없이 점검할 때
    사용하세요. dry-run 자체는 과금되지 않습니다.

    Args:
        query: 실행할 표준 SQL SELECT 쿼리
        project_id: 쿼리를 실행(빌링)할 GCP 프로젝트 ID. 비우면 허용된 기본 프로젝트를 사용합니다.
        max_rows: 최대 반환 행 수. 0이면 서버 기본값을 사용합니다. dry_run=True면 무시됩니다.
        dry_run: True면 실제 실행 없이 예상 스캔량·비용·스키마만 반환합니다.
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return _dumps({"error": str(e)})

    project_id = project_id or settings.default_project()
    rows = max_rows if max_rows and max_rows > 0 else settings.query_max_rows
    action = "dry_run" if dry_run else TOOL_ACTION["execute_sql"]
    # 실행 쿼리는 처리 대상(접속기록 ④)이므로 전문을 기록한다. dry-run도 쿼리 전문이
    # 곧 처리 대상이므로 동일하게 남긴다(실제 데이터는 읽지 않지만 스키마·스캔량이 노출됨).
    _audit(
        "execute_sql", email, action=action, project=project_id, query=query,
        max_rows=None if dry_run else rows, dry_run=dry_run or None,
    )
    result = await bq_client.execute_sql(creds, query, project_id, rows, dry_run=dry_run)
    _audit_result(
        "execute_sql", email, result, action=action, project=project_id,
        row_count=result.get("row_count"),
        total_bytes_processed=result.get("total_bytes_processed"),
        dry_run=dry_run or None,
    )
    return _dumps(result)


# ---------------------------------------------------------------------------
# MCP Streamable HTTP 마운트
# ---------------------------------------------------------------------------

# streamable_http_app()은 내부적으로 /mcp 라우트를 가지므로 루트에 마운트
app.mount("/", mcp_http_app)

# ---------------------------------------------------------------------------
# 메인
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # proxy_headers/forwarded_allow_ips: 프록시(LB/Istio) 뒤에서 X-Forwarded-Proto를 신뢰해
    # request.base_url이 https로 잡히도록 함 (OAuth 메타데이터 issuer 스킴 교정). Dockerfile CMD와 동일.
    uvicorn.run(app, host="0.0.0.0", port=settings.port, proxy_headers=True, forwarded_allow_ips="*")
