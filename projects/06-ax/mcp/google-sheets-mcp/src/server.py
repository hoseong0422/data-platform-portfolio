import json
import logging
import os
import socket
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
from sheets_client import GoogleSheetsClient
from docs_slides_client import DocsSlidesClient, DEFAULT_MAX_CHARS
from request_context import current_user_email
import access_policy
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

# 감사 레코드의 service 는 "도구가 접근한 서비스 + -mcp"다. 이 서버는 Sheets·Docs·Slides 를 함께
# 다루므로 도구별로 값을 나눈다(_tool_service). 시트 도구는 기존 값(google-sheets-mcp)을 그대로 유지해
# 적재·대시보드 쪽 호환을 깨지 않는다. 기록을 남긴 서버(replica)는 pod 필드로 식별한다.
DEFAULT_SERVICE = "google-sheets-mcp"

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


def _audit_meta(event: str, service: str = DEFAULT_SERVICE) -> dict:
    """감사 레코드의 공통 선행 필드를 만든다.

    로그 포맷의 `time`/`logger`는 message 밖에 있어, 감사 이벤트를 Kafka 등으로
    발행할 때 payload(= message 본문)에 포함되지 않는다. 따라서 접속기록에 필요한
    시각과 서비스 식별자를 레코드 안에 자립적으로 넣는다.

    - timestamp: 접속기록 ② 접속 일시. KST(+09:00) — 로그 포맷의 `time`은 컨테이너
                 TZ가 UTC라 UTC로 찍히므로 두 값은 9시간 차가 난다(offset으로 구분)
    - service  : 도구가 접근한 서비스(google-sheets-mcp / google-docs-mcp / google-slides-mcp). 여러 MCP가
                 같은 레코드 스키마와 같은 logger 이름("server")을 쓰므로 수집 후 구분 기준이 된다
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
        "service": service,
        "pod": POD_NAME,
    }


# ---------------------------------------------------------------------------
# 전역 인스턴스
# ---------------------------------------------------------------------------

current_client_ip: ContextVar[Optional[str]] = ContextVar("current_client_ip", default=None)

token_store = create_token_store()
oauth_handler = OAuthHandler(token_store)
sheets_client = GoogleSheetsClient()
docs_slides_client = DocsSlidesClient()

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
mcp = MCPServer("google-sheets")

# session manager 초기화를 위해 Starlette 앱을 먼저 생성
mcp_http_app = mcp.streamable_http_app(stateless_http=True, transport_security=_transport_security)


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
        "allowed_hosts": _default_hosts + settings.allowed_hosts_list,
        "oauth_redirect_uri": settings.get_oauth_redirect_uri(),
        "token_store_type": settings.token_store_type,
        # 파드마다 서로 다른 prefix로 떠 있으면 로그인이 파드 간에 공유되지 않으므로,
        # 기동 로그에 남겨 배포 시 값 불일치를 즉시 확인할 수 있게 한다.
        "redis_key_prefix": settings.redis_key_prefix,
        "google_client_id_set": bool(settings.google_client_id),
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

app = FastAPI(title="Google Sheets MCP Server", docs_url=None, redoc_url=None, lifespan=lifespan)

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
            return JSONResponse(
                {"error": "unauthorized", "message": "인증이 필요합니다. OAuth 인증을 먼저 완료해 주세요."},
                status_code=401,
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


# ---------------------------------------------------------------------------
# OAuth 엔드포인트
# ---------------------------------------------------------------------------


@app.get("/.well-known/oauth-authorization-server")
async def oauth_metadata(request: Request):
    return await oauth_handler.handle_metadata(request)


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
    creds = await oauth_handler.get_google_credentials(email)
    if not creds:
        raise ValueError("Google 인증 정보를 찾을 수 없습니다. 다시 로그인해 주세요.")
    return email, creds


# ---------------------------------------------------------------------------
# 감사 로깅 — 개인정보 접속기록 5개 항목 충족
#   1) 식별자(user)  2) 접속 일시(로그 포맷 time)  3) 접속지(ip)
#   4) 처리 대상(target: spreadsheet_id/range 등)  5) 수행업무(tool/action)
# ---------------------------------------------------------------------------

# 수행업무 분류 (조회/변경/삭제/출력)
TOOL_ACTION = {
    "list_spreadsheets": "read",
    "search_spreadsheets": "read",
    "get_spreadsheets_metadata": "read",
    "read_sheet": "read",
    "write_sheet": "update",
    "append_rows": "update",
    "create_spreadsheets_document": "create",
    "add_sheet": "update",
    "clear_range": "delete",
    "format_header": "update",
    "set_dropdown": "update",
    "set_conditional_format": "update",
    "set_column_widths": "update",
    "set_wrap": "update",
    "create_filter": "update",
    "delete_sheet": "delete",
    "batch_update": "update",
    "docs_list": "read",
    "docs_search": "read",
    "docs_read": "read",
    "slides_list": "read",
    "slides_search": "read",
    "slides_read": "read",
}

# 도구가 접근하는 서비스 (감사 레코드 service 필드). 접두사로 결정하고, 그 외는 google-sheets.
def _tool_service(tool: str) -> str:
    if tool.startswith("docs_"):
        return "google-docs-mcp"
    if tool.startswith("slides_"):
        return "google-slides-mcp"
    return DEFAULT_SERVICE


def _audit(tool: str, email: str, **target):
    """도구 호출을 접속기록 기준에 맞춰 구조화 로깅한다.

    target에는 처리 대상 식별자(spreadsheet_id, range 등)를 넘긴다. None 값은 생략된다.
    """
    record = _audit_meta("tool_call", _tool_service(tool))
    # 이 호출의 접근 정책 판정 결과를 담을 저장소를 새로 연다(_audit_result 가 읽는다).
    access_policy.begin_capture()
    record.update({
        "tool": tool,
        "action": TOOL_ACTION.get(tool, "unknown"),
        "user": email,
        "ip": current_client_ip.get(),
    })
    record.update({k: v for k, v in target.items() if v is not None})
    logger.info(json.dumps(record, ensure_ascii=False))
    audit_publisher.publish(record)


def _audit_result(tool: str, email: str, result: dict, **extra):
    """도구 실행 결과(성공/정책 거부/오류)를 로깅한다.

    sheets_client가 오류 dict에 넣는 내부 마커 `_status`(denied|error)를 꺼내
    status로 기록하고, 사용자 응답에 노출되지 않도록 result에서 제거한다.
    """
    status = result.pop("_status", None) if isinstance(result, dict) else None
    record = _audit_meta("tool_result", _tool_service(tool))
    record.update({
        "tool": tool,
        "action": TOOL_ACTION.get(tool, "unknown"),
        "user": email,
        "ip": current_client_ip.get(),
    })
    if isinstance(result, dict) and "error" in result:
        record["status"] = status or "error"
        record["reason"] = result["error"]
    else:
        record["status"] = "success"
    # 접근 정책 판정 경로(policy_path/exception_basis/approval_ref/drive_id/reason_code 등)
    record.update(access_policy.captured())
    record.update({k: v for k, v in extra.items() if v is not None})
    logger.info(json.dumps(record, ensure_ascii=False))
    audit_publisher.publish(record)


# ---------------------------------------------------------------------------
# MCP 툴
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_spreadsheets(page_size: int = 20) -> str:
    """사용자가 접근 가능한 Google Drive 내 spreadsheets 문서 목록을 조회합니다.

    Args:
        page_size: 조회할 최대 개수 (기본값: 20)
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("list_spreadsheets", email)
    result = await sheets_client.list_spreadsheets(creds, page_size)
    _audit_result("list_spreadsheets", email, result)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def search_spreadsheets(name: str, exact: bool = False, content: bool = False) -> str:
    """spreadsheets 문서를 이름(기본) 또는 내용으로 검색하여 ID/URL을 조회합니다.

    ID를 모를 때 문서 이름만으로 spreadsheets 문서를 찾아 이후 작업에 사용할 수 있습니다.
    제목을 모르고 내용만 알면 content=True 로 본문까지 검색합니다.

    Args:
        name: 검색어. 기본은 문서 이름(전체 또는 일부), content=True 이면 제목·본문에서 찾을 단어
        exact: True이면 이름이 정확히 일치하는 문서만 검색 (기본값: False, 부분 일치). content=True 이면 무시
        content: True이면 제목·본문 전체(Google Drive 색인)에서 검색, 결과는 관련도 순 (기본값: False).
                 단어 단위로 매칭되므로 짧은 핵심 단어로 검색하는 것이 좋습니다
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("search_spreadsheets", email, name=name, content=content or None)
    result = await sheets_client.search_spreadsheets(creds, name, exact, content)
    _audit_result("search_spreadsheets", email, result, name=name, content=content or None)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_spreadsheets_metadata(spreadsheet_id: str) -> str:
    """spreadsheets 문서의 메타데이터 및 sheet 목록을 조회합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("get_spreadsheets_metadata", email, spreadsheet_id=spreadsheet_id)
    result = await sheets_client.get_spreadsheets_metadata(creds, spreadsheet_id)
    _audit_result("get_spreadsheets_metadata", email, result, spreadsheet_id=spreadsheet_id)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def read_sheet(spreadsheet_id: str, range: str) -> str:
    """특정 sheet의 셀 범위 데이터를 읽습니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        range: 읽을 범위 (예: "Sheet1!A1:D10")
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("read_sheet", email, spreadsheet_id=spreadsheet_id, range=range)
    result = await sheets_client.read_sheet(creds, spreadsheet_id, range)
    _audit_result("read_sheet", email, result, spreadsheet_id=spreadsheet_id, range=range)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def write_sheet(spreadsheet_id: str, range: str, values: list[list[str]]) -> str:
    """특정 sheet의 셀 범위에 데이터를 씁니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        range: 쓸 범위 (예: "Sheet1!A1:D3")
        values: 2차원 배열 형태의 데이터 (예: [["이름","나이"],["홍길동","30"]])
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("write_sheet", email, spreadsheet_id=spreadsheet_id, range=range)
    result = await sheets_client.write_sheet(creds, spreadsheet_id, range, values)
    _audit_result("write_sheet", email, result, spreadsheet_id=spreadsheet_id, range=range)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def append_rows(spreadsheet_id: str, range: str, values: list[list[str]]) -> str:
    """sheet 마지막 행 뒤에 데이터를 추가합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        range: 추가할 sheet 범위 (예: "Sheet1!A:D")
        values: 2차원 배열 형태의 데이터
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("append_rows", email, spreadsheet_id=spreadsheet_id, range=range)
    result = await sheets_client.append_rows(creds, spreadsheet_id, range, values)
    _audit_result("append_rows", email, result, spreadsheet_id=spreadsheet_id, range=range)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def clear_range(spreadsheet_id: str, range: str) -> str:
    """특정 셀 범위의 데이터를 삭제합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        range: 삭제할 범위 (예: "Sheet1!A1:D10")
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("clear_range", email, spreadsheet_id=spreadsheet_id, range=range)
    result = await sheets_client.clear_range(creds, spreadsheet_id, range)
    _audit_result("clear_range", email, result, spreadsheet_id=spreadsheet_id, range=range)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def create_spreadsheets_document(title: str, drive_id: str = "") -> str:
    """새 Google spreadsheets 문서를 생성합니다.

    접근 정책상 허용된 공유 드라이브가 설정되어 있으면, 새 문서는 해당 공유 드라이브에 생성됩니다.
    허용 드라이브가 여러 개이면 drive_id로 생성 위치를 지정해야 합니다.

    Args:
        title: spreadsheets 문서 제목
        drive_id: (선택) 생성할 공유 드라이브 ID. 허용 드라이브가 여러 개일 때 필요
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("create_spreadsheets_document", email, title=title, drive_id=drive_id or None)
    result = await sheets_client.create_spreadsheets_document(creds, title, drive_id)
    _audit_result("create_spreadsheets_document", email, result, title=title, drive_id=drive_id or None)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def add_sheet(spreadsheet_id: str, title: str) -> str:
    """기존 spreadsheets 문서에 새 sheet를 추가합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        title: 새 sheet 이름
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("add_sheet", email, spreadsheet_id=spreadsheet_id, title=title)
    result = await sheets_client.add_sheet(creds, spreadsheet_id, title)
    _audit_result("add_sheet", email, result, spreadsheet_id=spreadsheet_id, title=title)
    return json.dumps(result, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# 서식 도구 (granular)
# ---------------------------------------------------------------------------


@mcp.tool()
async def format_header(
    spreadsheet_id: str,
    range: str,
    bold: bool = True,
    background: str = "#f1f3f4",
    freeze: bool = True,
) -> str:
    """헤더 행에 볼드/배경색을 적용하고 선택적으로 행을 고정합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        range: 서식을 적용할 헤더 범위 (예: "Sheet1!A1:D1")
        bold: 볼드 적용 여부 (기본값: True)
        background: 배경색 hex 코드 (기본값: "#f1f3f4")
        freeze: 헤더 행 고정 여부 (기본값: True)
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("format_header", email, spreadsheet_id=spreadsheet_id, range=range)
    result = await sheets_client.format_header(creds, spreadsheet_id, range, bold, background, freeze)
    _audit_result("format_header", email, result, spreadsheet_id=spreadsheet_id, range=range)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def set_dropdown(spreadsheet_id: str, range: str, values: list[str], strict: bool = True) -> str:
    """범위에 드롭다운(목록 데이터 유효성 검사)을 설정합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        range: 드롭다운을 적용할 범위 (예: "Sheet1!C2:C100")
        values: 선택 가능한 값 목록 (예: ["진행중", "완료", "보류"])
        strict: True이면 목록 외 값 입력을 거부 (기본값: True)
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("set_dropdown", email, spreadsheet_id=spreadsheet_id, range=range)
    result = await sheets_client.set_dropdown(creds, spreadsheet_id, range, values, strict)
    _audit_result("set_dropdown", email, result, spreadsheet_id=spreadsheet_id, range=range)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def set_conditional_format(spreadsheet_id: str, range: str, rules: list[dict]) -> str:
    """값 일치 기반 조건부 서식 규칙을 추가합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        range: 조건부 서식을 적용할 범위 (예: "Sheet1!C2:C100")
        rules: 규칙 목록. 각 규칙은 {"value": 일치값, "background": hex색상}
               (예: [{"value": "완료", "background": "#b7e1cd"}])
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("set_conditional_format", email, spreadsheet_id=spreadsheet_id, range=range)
    result = await sheets_client.set_conditional_format(creds, spreadsheet_id, range, rules)
    _audit_result("set_conditional_format", email, result, spreadsheet_id=spreadsheet_id, range=range)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def set_column_widths(spreadsheet_id: str, sheet: str, widths: list[int]) -> str:
    """sheet의 A열부터 순서대로 열 너비(픽셀)를 설정합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        sheet: 대상 sheet 이름 (예: "Sheet1")
        widths: A열부터 순서대로 적용할 너비 픽셀 목록 (예: [120, 80, 200])
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("set_column_widths", email, spreadsheet_id=spreadsheet_id, sheet=sheet)
    result = await sheets_client.set_column_widths(creds, spreadsheet_id, sheet, widths)
    _audit_result("set_column_widths", email, result, spreadsheet_id=spreadsheet_id, sheet=sheet)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def set_wrap(spreadsheet_id: str, range: str) -> str:
    """범위 셀에 텍스트 줄바꿈(WRAP)을 적용합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        range: 줄바꿈을 적용할 범위 (예: "Sheet1!A1:D100")
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("set_wrap", email, spreadsheet_id=spreadsheet_id, range=range)
    result = await sheets_client.set_wrap(creds, spreadsheet_id, range)
    _audit_result("set_wrap", email, result, spreadsheet_id=spreadsheet_id, range=range)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def create_filter(spreadsheet_id: str, range: str) -> str:
    """범위에 기본 필터를 생성합니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        range: 필터를 적용할 범위 (예: "Sheet1!A1:D100")
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("create_filter", email, spreadsheet_id=spreadsheet_id, range=range)
    result = await sheets_client.create_filter(creds, spreadsheet_id, range)
    _audit_result("create_filter", email, result, spreadsheet_id=spreadsheet_id, range=range)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def delete_sheet(spreadsheet_id: str, sheet_id: int) -> str:
    """sheetId로 sheet를 삭제합니다.

    sheet_id는 get_spreadsheets_metadata로 확인할 수 있는 숫자 ID입니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        sheet_id: 삭제할 sheet의 숫자 sheetId
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("delete_sheet", email, spreadsheet_id=spreadsheet_id, sheet_id=sheet_id)
    result = await sheets_client.delete_sheet(creds, spreadsheet_id, sheet_id)
    _audit_result("delete_sheet", email, result, spreadsheet_id=spreadsheet_id, sheet_id=sheet_id)
    return json.dumps(result, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# 고급 escape hatch
# ---------------------------------------------------------------------------


@mcp.tool()
async def batch_update(spreadsheet_id: str, requests: list[dict]) -> str:
    """원시 Sheets batchUpdate 요청을 직접 실행하는 escape hatch입니다.

    전용 서식 도구로 표현되지 않는 고급 작업(병합, 테두리, 차트 등)에 사용합니다.
    requests는 Google Sheets API의 Request 객체 배열입니다.

    Args:
        spreadsheet_id: Google spreadsheets 문서 ID
        requests: Sheets API batchUpdate Request 객체 목록
    """
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    _audit("batch_update", email, spreadsheet_id=spreadsheet_id)
    result = await sheets_client.batch_update(creds, spreadsheet_id, requests)
    _audit_result("batch_update", email, result, spreadsheet_id=spreadsheet_id)
    return json.dumps(result, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Google Docs · Slides (읽기 전용)
# ---------------------------------------------------------------------------


async def _docs_slides_call(tool: str, fn, **target) -> str:
    try:
        email, creds = await _get_credentials()
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    _audit(tool, email, **target)
    result = await fn(creds)
    _audit_result(tool, email, result, **target)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def docs_list(page_size: int = 20) -> str:
    """접근 가능한 Google Docs 문서 목록을 최근 수정 순으로 조회합니다.

    Args:
        page_size: 조회할 최대 개수 (기본값: 20)
    """
    return await _docs_slides_call(
        "docs_list", lambda c: docs_slides_client.list_files(c, "docs", page_size),
    )


@mcp.tool()
async def docs_search(name: str, exact: bool = False, content: bool = False) -> str:
    """Google Docs 문서를 이름(기본) 또는 내용으로 검색해 ID/URL을 조회합니다.

    Args:
        name: 검색어. 기본은 문서 이름(전체 또는 일부), content=True 이면 제목·본문에서 찾을 단어
        exact: True이면 이름이 정확히 일치하는 문서만 검색 (기본값: False, 부분 일치). content=True 이면 무시
        content: True이면 제목·본문 전체(Google Drive 색인)에서 검색, 결과는 관련도 순 (기본값: False).
                 단어 단위로 매칭되므로 짧은 핵심 단어로 검색하는 것이 좋습니다
    """
    return await _docs_slides_call(
        "docs_search", lambda c: docs_slides_client.search_files(c, "docs", name, exact, content),
        name=name, content=content or None,
    )


@mcp.tool()
async def docs_read(document_id: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Google Docs 문서 본문을 마크다운(미지원 시 일반 텍스트)으로 읽습니다. 수정은 지원하지 않습니다.

    Args:
        document_id: Google Docs 문서 ID (URL의 /document/d/<ID>/ 부분)
        max_chars: 반환할 최대 글자 수 (기본값: 100000). 넘으면 앞부분만 반환하고 truncated=true
    """
    return await _docs_slides_call(
        "docs_read", lambda c: docs_slides_client.read_text(c, "docs", document_id, max_chars),
        document_id=document_id,
    )


@mcp.tool()
async def slides_list(page_size: int = 20) -> str:
    """접근 가능한 Google Slides 프레젠테이션 목록을 최근 수정 순으로 조회합니다.

    Args:
        page_size: 조회할 최대 개수 (기본값: 20)
    """
    return await _docs_slides_call(
        "slides_list", lambda c: docs_slides_client.list_files(c, "slides", page_size),
    )


@mcp.tool()
async def slides_search(name: str, exact: bool = False, content: bool = False) -> str:
    """Google Slides 프레젠테이션을 이름(기본) 또는 내용으로 검색해 ID/URL을 조회합니다.

    Args:
        name: 검색어. 기본은 프레젠테이션 이름(전체 또는 일부), content=True 이면 제목·본문에서 찾을 단어
        exact: True이면 이름이 정확히 일치하는 프레젠테이션만 검색 (기본값: False, 부분 일치). content=True 이면 무시
        content: True이면 제목·본문 전체(Google Drive 색인)에서 검색, 결과는 관련도 순 (기본값: False).
                 단어 단위로 매칭되므로 짧은 핵심 단어로 검색하는 것이 좋습니다
    """
    return await _docs_slides_call(
        "slides_search", lambda c: docs_slides_client.search_files(c, "slides", name, exact, content),
        name=name, content=content or None,
    )


@mcp.tool()
async def slides_read(presentation_id: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Google Slides 프레젠테이션의 슬라이드 텍스트를 읽습니다. 수정은 지원하지 않습니다.

    Args:
        presentation_id: Google Slides 프레젠테이션 ID (URL의 /presentation/d/<ID>/ 부분)
        max_chars: 반환할 최대 글자 수 (기본값: 100000). 넘으면 앞부분만 반환하고 truncated=true
    """
    return await _docs_slides_call(
        "slides_read", lambda c: docs_slides_client.read_text(c, "slides", presentation_id, max_chars),
        presentation_id=presentation_id,
    )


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
