import asyncio
import logging
import re

from google.api_core import exceptions as gexc
from google.auth import credentials as ga_credentials
from google.cloud import bigquery

import access_policy
from config import settings

logger = logging.getLogger(__name__)

# 읽기 전용 서버에서 execute_sql이 허용하는 statement 유형.
READ_ONLY_STATEMENT_TYPES = {"SELECT"}

_TIB = 1024 ** 4

# 실제 실행 잡에 붙이는 BigQuery job label. INFORMATION_SCHEMA.JOBS* 에서
# `labels` 로 이 MCP 가 만든 잡을 골라낼 때 쓴다. 고정값이라 설정으로 빼지 않는다.
# 이메일, 쿼리 텍스트 등 사용자 식별 정보나 처리 내용은 라벨에 넣지 않는다
# (JOBS 뷰는 프로젝트 권한자 누구나 볼 수 있고, 라벨은 결제 내보내기에도 실린다).
JOB_LABELS = {"source": "bq-mcp"}

# 감사 로그 전달용 내부 키. server._audit_result() 가 꺼내 기록하고 응답에서 지운다.
JOB_ID_KEY = "_job_id"
JOB_LOCATION_KEY = "_job_location"

_LABEL_INVALID_CHARS = re.compile(r"[^a-z0-9_-]")
_LABEL_MAX_LEN = 63


def normalize_label_value(value) -> str:
    """BigQuery 라벨 값 규칙(소문자, 숫자, `_`, `-`, 최대 63자)에 맞게 정규화한다.

    소문자로 바꾸고, 허용 외 문자는 `_` 로 치환한 뒤 63자로 자른다. 빈 값도 허용된다.
    """
    text = "" if value is None else str(value)
    return _LABEL_INVALID_CHARS.sub("_", text.lower())[:_LABEL_MAX_LEN]


def job_labels() -> dict:
    """실제 실행 잡에 붙일 라벨. 키와 값 모두 정규화한다(키는 비면 버린다)."""
    labels = {}
    for key, value in JOB_LABELS.items():
        norm_key = normalize_label_value(key)
        if norm_key:
            labels[norm_key] = normalize_label_value(value)
    return labels


def _human_bytes(num_bytes: int) -> str:
    """스캔량을 사람이 읽는 단위로 변환한다 (감사 로그가 아니라 사용자 응답용)."""
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TiB"  # 도달하지 않음 (루프에서 TiB로 반환)


def _estimate_cost_usd(num_bytes: int) -> float | None:
    """온디맨드 단가 기준 예상 비용. 단가가 0이면 계산하지 않는다(None)."""
    price = settings.query_price_per_tib_usd
    if not price or price <= 0:
        return None
    # 소액 쿼리도 0으로 뭉개지지 않게 6자리까지 남긴다.
    return round(num_bytes / _TIB * price, 6)


class BigQueryClient:
    """google-cloud-bigquery 래퍼. 모든 메서드는 호출한 사용자 본인 권한의 credentials로
    동작하며(OAuth 직접 또는 서비스 계정의 DWD 위임), BigQuery IAM이 데이터셋 단위 차등
    권한을 강제한다. MCP 레이어는 access_policy로 프로젝트/데이터셋 allowlist를 추가 강제한다."""

    @staticmethod
    def _client(credentials: ga_credentials.Credentials, project: str) -> bigquery.Client:
        return bigquery.Client(credentials=credentials, project=project)

    @staticmethod
    def _handle_error(e: Exception, operation: str) -> dict:
        status = getattr(e, "code", None)
        reason = getattr(e, "message", str(e))
        if status == 403:
            msg = f"권한이 없습니다. '{operation}'에 대한 BigQuery 접근 권한(IAM)을 확인해 주세요."
        elif status == 404:
            msg = "리소스를 찾을 수 없습니다. 프로젝트/데이터셋/테이블 ID를 확인해 주세요."
        elif status == 400:
            msg = f"잘못된 요청입니다 ('{operation}'): {reason}"
        elif status == 429:
            msg = "API 요청 한도를 초과했습니다. 잠시 후 다시 시도해 주세요."
        else:
            msg = f"'{operation}' 중 오류가 발생했습니다 (HTTP {status}): {reason}"
        # _status는 감사 로깅용 내부 마커 — server._audit_result()가 제거 후 로깅
        return {"error": msg, "_status": "error"}

    # ---- list_dataset_ids ----

    @staticmethod
    async def list_dataset_ids(credentials: ga_credentials.Credentials, project_id: str) -> dict:
        def _call():
            access_policy.ensure_project_allowed(project_id)
            client = BigQueryClient._client(credentials, project_id)
            datasets = list(client.list_datasets(project=project_id))
            ids = [
                d.dataset_id
                for d in datasets
                if access_policy.is_dataset_allowed(project_id, d.dataset_id)
            ]
            return {"project_id": project_id, "dataset_ids": ids}

        try:
            return await asyncio.to_thread(_call)
        except access_policy.AccessDeniedError as e:
            return {"error": str(e), "_status": "denied"}
        except gexc.GoogleAPICallError as e:
            return BigQueryClient._handle_error(e, "데이터셋 목록 조회")

    # ---- get_dataset_info ----

    @staticmethod
    async def get_dataset_info(credentials: ga_credentials.Credentials, project_id: str, dataset_id: str) -> dict:
        def _call():
            access_policy.ensure_dataset_allowed(project_id, dataset_id)
            client = BigQueryClient._client(credentials, project_id)
            ds = client.get_dataset(f"{project_id}.{dataset_id}")
            return {
                "project_id": ds.project,
                "dataset_id": ds.dataset_id,
                "location": ds.location,
                "friendly_name": ds.friendly_name,
                "description": ds.description,
                "default_table_expiration_ms": ds.default_table_expiration_ms,
                "labels": dict(ds.labels or {}),
                "created": ds.created,
                "modified": ds.modified,
            }

        try:
            return await asyncio.to_thread(_call)
        except access_policy.AccessDeniedError as e:
            return {"error": str(e), "_status": "denied"}
        except gexc.GoogleAPICallError as e:
            return BigQueryClient._handle_error(e, "데이터셋 정보 조회")

    # ---- list_table_ids ----

    @staticmethod
    async def list_table_ids(credentials: ga_credentials.Credentials, project_id: str, dataset_id: str) -> dict:
        def _call():
            access_policy.ensure_dataset_allowed(project_id, dataset_id)
            client = BigQueryClient._client(credentials, project_id)
            tables = list(client.list_tables(f"{project_id}.{dataset_id}"))
            return {
                "project_id": project_id,
                "dataset_id": dataset_id,
                "tables": [
                    {"table_id": t.table_id, "type": t.table_type}
                    for t in tables
                ],
            }

        try:
            return await asyncio.to_thread(_call)
        except access_policy.AccessDeniedError as e:
            return {"error": str(e), "_status": "denied"}
        except gexc.GoogleAPICallError as e:
            return BigQueryClient._handle_error(e, "테이블 목록 조회")

    # ---- get_table_info ----

    @staticmethod
    async def get_table_info(credentials: ga_credentials.Credentials, project_id: str, dataset_id: str, table_id: str) -> dict:
        def _call():
            access_policy.ensure_dataset_allowed(project_id, dataset_id)
            client = BigQueryClient._client(credentials, project_id)
            t = client.get_table(f"{project_id}.{dataset_id}.{table_id}")

            def _schema(fields):
                out = []
                for f in fields:
                    entry = {
                        "name": f.name,
                        "type": f.field_type,
                        "mode": f.mode,
                        "description": f.description,
                    }
                    if f.fields:
                        entry["fields"] = _schema(f.fields)
                    out.append(entry)
                return out

            info = {
                "project_id": t.project,
                "dataset_id": t.dataset_id,
                "table_id": t.table_id,
                "type": t.table_type,
                "description": t.description,
                "num_rows": t.num_rows,
                "num_bytes": t.num_bytes,
                "created": t.created,
                "modified": t.modified,
                "schema": _schema(t.schema),
            }
            if t.time_partitioning:
                info["time_partitioning"] = {
                    "type": t.time_partitioning.type_,
                    "field": t.time_partitioning.field,
                }
            if t.clustering_fields:
                info["clustering_fields"] = list(t.clustering_fields)
            if t.table_type == "VIEW" and t.view_query:
                info["view_query"] = t.view_query
            return info

        try:
            return await asyncio.to_thread(_call)
        except access_policy.AccessDeniedError as e:
            return {"error": str(e), "_status": "denied"}
        except gexc.GoogleAPICallError as e:
            return BigQueryClient._handle_error(e, "테이블 정보 조회")

    # ---- execute_sql (읽기 전용) ----

    @staticmethod
    async def execute_sql(
        credentials: ga_credentials.Credentials,
        query: str,
        project_id: str,
        max_rows: int,
        dry_run: bool = False,
    ) -> dict:
        # 실제 실행 잡이 만들어지면 채운다. 실행 단계에서 오류가 나도 감사 로그에
        # job_id 를 남기기 위해 _call 밖에 둔다(dry-run 잡은 기록이 남지 않아 넣지 않는다).
        job_ref: dict = {}

        def _call():
            access_policy.ensure_project_allowed(project_id)
            client = BigQueryClient._client(credentials, project_id)
            location = settings.default_location or None

            # 1. Dry-run: statement 유형 + 참조 테이블 + 처리량 검증
            dry_cfg = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
            dry_job = client.query(query, job_config=dry_cfg, location=location)

            stmt = (dry_job.statement_type or "").upper()
            if stmt not in READ_ONLY_STATEMENT_TYPES:
                raise access_policy.AccessDeniedError(
                    f"읽기 전용 서버입니다. 허용되지 않은 쿼리 유형입니다: "
                    f"{stmt or 'UNKNOWN'} (SELECT 쿼리만 실행 가능)"
                )

            direct_refs = access_policy.extract_direct_dataset_refs(query, project_id)
            access_policy.ensure_tables_allowed(dry_job.referenced_tables or [], direct_refs)

            bytes_processed = dry_job.total_bytes_processed or 0
            cap = settings.query_max_bytes_billed

            if dry_run:
                # 검증까지만 수행하고 실제 job은 만들지 않는다. 한도 초과도 여기서는
                # 거부하지 않고 플래그로만 알린다 — dry-run 자체는 과금되지 않으므로
                # "실행하면 막힌다"는 사실을 알려 주는 편이 사용자에게 유용하다.
                result = {
                    "dry_run": True,
                    "statement_type": stmt,
                    "total_bytes_processed": bytes_processed,
                    "total_bytes_human": _human_bytes(bytes_processed),
                    "referenced_tables": [
                        f"{t.project}.{t.dataset_id}.{t.table_id}"
                        for t in (dry_job.referenced_tables or [])
                    ],
                    "schema": [
                        {"name": f.name, "type": f.field_type, "mode": f.mode}
                        for f in (dry_job.schema or [])
                    ],
                }
                cost = _estimate_cost_usd(bytes_processed)
                if cost is not None:
                    result["estimated_cost_usd"] = cost
                    result["cost_note"] = (
                        f"온디맨드 ${settings.query_price_per_tib_usd}/TiB 기준 참고값 — "
                        "정액 요금제·월 무료 제공량·쿼리 캐시 적용 시 실제 청구액과 다를 수 있습니다."
                    )
                if cap:
                    result["max_bytes_billed"] = cap
                    result["exceeds_max_bytes_billed"] = bytes_processed > cap
                return result

            if cap and bytes_processed > cap:
                raise access_policy.AccessDeniedError(
                    f"쿼리 예상 처리량({bytes_processed:,} bytes)이 한도({cap:,} bytes)를 "
                    f"초과합니다. 쿼리 범위를 좁혀 주세요."
                )

            # 2. 실제 실행
            run_cfg = bigquery.QueryJobConfig(use_query_cache=True, labels=job_labels())
            if cap:
                run_cfg.maximum_bytes_billed = cap
            job = client.query(query, job_config=run_cfg, location=location)
            job_ref[JOB_ID_KEY] = job.job_id
            job_ref[JOB_LOCATION_KEY] = job.location
            rows = job.result(max_results=max_rows)

            records = [dict(row.items()) for row in rows]
            total = rows.total_rows
            return {
                "statement_type": stmt,
                "schema": [
                    {"name": f.name, "type": f.field_type, "mode": f.mode}
                    for f in (rows.schema or [])
                ],
                "rows": records,
                "row_count": len(records),
                "total_rows": total,
                "truncated": total is not None and total > len(records),
                "total_bytes_processed": bytes_processed,
                "total_bytes_human": _human_bytes(bytes_processed),
            }

        try:
            result = await asyncio.to_thread(_call)
        except access_policy.AccessDeniedError as e:
            result = {"error": str(e), "_status": "denied"}
        except gexc.GoogleAPICallError as e:
            result = BigQueryClient._handle_error(e, "쿼리 사전 검사" if dry_run else "쿼리 실행")
        result.update({k: v for k, v in job_ref.items() if v})
        return result
