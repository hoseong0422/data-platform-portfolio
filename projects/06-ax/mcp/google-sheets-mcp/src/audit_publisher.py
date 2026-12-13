"""감사 이벤트를 Kafka REST Proxy로 발행한다.

**stdout 로그가 1차 기록이고 이 발행은 2차 경로다.** 발행이 실패해도 접속기록 자체는
stdout → Cloud Logging에 남아 있으므로(= fallback), 발행 실패가 도구 호출을 막아서는
안 된다. 따라서:

  - 요청 경로를 블로킹하지 않는다 (fire-and-forget task)
  - 짧은 타임아웃 (`KAFKA_REST_TIMEOUT`)
  - 실패는 `audit_publish_failed` 로그로만 남긴다 — `event_id`로 stdout 원본과
    대조해 나중에 재적재할 수 있다

Confluent REST Proxy v2 형식으로 보낸다:

    POST /topics/<topic>
    Content-Type: application/vnd.kafka.json.v2+json
    {"records": [{"key": "<correlation_id>", "value": {"schema": {...}, "payload": {...}}}]}

value 는 Kafka Connect JSON 봉투다 — 적재측이 GCS 에 Parquet 으로 쓰려면 스키마가
필요하기 때문이다. 자세한 이유는 `_envelope` 위 주석 참고.

topic은 3개 MCP가 공유하므로(`mcp_logs`) 레코드의 `service` 필드가 유일한 구분
수단이다 — `server.py`의 `_audit_meta()` 참고.

주의: Kafka topic retention은 7일(2026-08 기준)이다. 접속기록 장기 보관(1~2년)은
소비 측 적재 저장소가 책임진다 — 이 경로는 전송 버퍼일 뿐이다.
"""
import asyncio
import json
import logging
from typing import Optional, Set

import httpx

from config import settings

logger = logging.getLogger(__name__)

# Confluent REST Proxy v2 — value를 JSON 객체로 그대로 실어보낸다(스키마 레지스트리 불필요)
_CONTENT_TYPE = "application/vnd.kafka.json.v2+json"

# --- Kafka Connect JSON 봉투 ------------------------------------------------
# 적재측(Kafka Connect → GCS Parquet)은 **스키마가 있어야** 동작한다. schemaless
# JSON 을 Parquet 커넥터에 물리면 `SchemaProjectorException: Record must have
# schemas for key and value` 로 태스크가 죽는다. Schema Registry 를 두지 않고
# 풀기 위해, 발행 시점에 Connect 가 이해하는 {"schema":…, "payload":…} 봉투를
# 씌운다(= JsonConverter 의 schemas.enable=true 형식).
#
# 컬럼을 고정하는 이유가 핵심이다. discovery-mcp 는 도구 인자 전체를 레코드에
# 펼치므로(server.py AuditMiddleware), 그대로 두면 새 도구가 생길 때마다 컬럼이
# 늘어난다. Parquet 에서 이는 파일 분할·BigQuery 로드 시 컬럼 유실로 이어지고,
# 인자 이름이 '@' 로 시작하면 Avro 이름 규칙 위반으로 커넥터가 조용히 멈춘다
# (예외가 flush() 에서 나 errors.tolerance=all 로도 못 막고 DLQ 에도 안 남는다).
# 따라서 고정 필드만 컬럼으로 두고 나머지는 payload JSON 문자열로 접는다.
# 조회는 BigQuery 에서 JSON_VALUE(payload, '$.asset_id') 로 한다.
_FIXED = (
    "event", "event_id", "correlation_id", "timestamp", "service", "pod",
    "tool", "action", "user", "ip", "status", "reason",
)

_SCHEMA = {
    "type": "struct",
    "name": "mcp_audit",
    "optional": False,
    "fields": [
        {"field": "event", "type": "string", "optional": False},
        {"field": "event_id", "type": "string", "optional": False},
        {"field": "correlation_id", "type": "string", "optional": False},
        {"field": "timestamp", "type": "string", "optional": False},
        {"field": "service", "type": "string", "optional": False},
        {"field": "pod", "type": "string", "optional": True},
        {"field": "tool", "type": "string", "optional": True},
        {"field": "action", "type": "string", "optional": True},
        {"field": "user", "type": "string", "optional": True},
        {"field": "ip", "type": "string", "optional": True},
        {"field": "status", "type": "string", "optional": True},
        {"field": "reason", "type": "string", "optional": True},
        {"field": "payload", "type": "string", "optional": True},
    ],
}


def _envelope(record: dict) -> dict:
    """고정 필드는 컬럼으로, 나머지는 payload JSON 문자열로 접어 봉투에 담는다.

    sort_keys=True 는 취향이 아니라 요건이다. 적재측 파일명이
    `<topic>+<partition>+<offset>` 으로 결정론적이라 재처리 시 같은 이름을
    덮어쓰는데, 필드 순서가 흔들리면 같은 입력이 다른 바이트를 만들어
    "덮어쓰기"가 아니라 내용이 바뀐 파일이 된다.
    """
    body = {key: record.get(key) for key in _FIXED}
    rest = {k: v for k, v in record.items() if k not in _FIXED}
    body["payload"] = (
        json.dumps(rest, ensure_ascii=False, sort_keys=True, default=str)
        if rest else None
    )
    return {"schema": _SCHEMA, "payload": body}

_client: Optional[httpx.AsyncClient] = None

# fire-and-forget task의 강한 참조를 유지한다. 로컬 변수만 두면 GC가 실행 중인 task를
# 수거해 발행이 조용히 취소될 수 있다(asyncio.create_task 문서의 알려진 함정).
_pending: Set[asyncio.Task] = set()


def _get_client() -> httpx.AsyncClient:
    """AsyncClient를 지연 생성한다.

    모듈 import 시점에 만들면 이벤트 루프가 없어 실패하므로 첫 발행 때 만든다.
    커넥션 풀을 재사용해 도구 호출마다 TLS 핸드셰이크를 반복하지 않는다.
    """
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=settings.kafka_rest_timeout)
    return _client


def publish(record: dict) -> None:
    """감사 레코드 발행을 예약한다. 호출자를 절대 블로킹하지 않는다.

    이벤트 루프가 없는 컨텍스트(동기 코드/stdio 모드)에서 호출되면 조용히 생략한다 —
    그 경우에도 stdout 로그는 이미 남아 있다.
    """
    if not settings.kafka_audit_enabled:
        return
    try:
        task = asyncio.create_task(_send(record))
    except RuntimeError:
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def _send(record: dict) -> None:
    url = f"{settings.kafka_rest_url.rstrip('/')}/topics/{settings.kafka_rest_topic}"
    # partition key = correlation_id. 한 도구 호출의 tool_call → tool_result 가 같은
    # 파티션으로 들어가 순서가 보존되고, 적재측이 파티션 로컬에서 짝을 조립할 수 있다.
    #
    # user 를 key 로 쓰지 않는 이유:
    #   - uuid 해싱이라 파티션 분산이 균등하다. user 는 소수 헤비 유저가 한 파티션에
    #     몰려 lag 편향을 만든다(MCP 는 소수가 대량 호출하는 패턴).
    #   - key 에 이메일(개인정보)이 실리지 않는다. Kafka UI 목록·모니터링 지표 라벨 등
    #     value 본문보다 노출 지점이 넓은 곳에 원문이 남지 않는다.
    # 대신 사용자 단위 집계(연속 denied 탐지 등)는 파티션을 넘나들므로 적재측에서
    # 재파티셔닝하거나 전역 집계로 처리해야 한다.
    payload = {
        "records": [{"key": record.get("correlation_id"), "value": _envelope(record)}]
    }
    try:
        response = await _get_client().post(
            url,
            content=json.dumps(payload, ensure_ascii=False, default=str),
            headers={"Content-Type": _CONTENT_TYPE},
        )
        if response.status_code >= 400:
            _log_failure(record, f"http_{response.status_code}", response.text[:200])
    except Exception as e:  # noqa: BLE001 - 발행 실패가 도구 호출을 깨뜨리면 안 된다
        _log_failure(record, type(e).__name__, str(e)[:200])


def _log_failure(record: dict, reason: str, detail: str) -> None:
    """발행 실패를 남긴다. event_id로 stdout 원본을 찾아 재적재할 수 있다."""
    logger.warning(json.dumps({
        "event": "audit_publish_failed",
        "event_id": record.get("event_id"),
        "correlation_id": record.get("correlation_id"),
        "target_event": record.get("event"),
        "reason": reason,
        "detail": detail,
    }, ensure_ascii=False))


async def aclose(drain_timeout: float = 5.0) -> None:
    """종료 시 진행 중인 발행을 짧게 기다린 뒤 커넥션을 닫는다.

    SIGTERM 직후 미완료 발행은 유실될 수 있으나, stdout 로그가 남아 있어
    접속기록 자체가 사라지지는 않는다.
    """
    global _client
    if _pending:
        await asyncio.wait(set(_pending), timeout=drain_timeout)
    if _client is not None:
        await _client.aclose()
        _client = None
