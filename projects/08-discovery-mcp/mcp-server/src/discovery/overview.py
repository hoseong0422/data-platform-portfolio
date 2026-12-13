"""discovery.overview — 조회 가능한 자산을 2분류(데이터 소스 / 데이터 파이프라인)로 개요.

최초 호출 시 사용자에게 "무엇을 조회할 수 있는지"를 보여주기 위한 도구. 반환은
두 축으로 나뉜다:

  📦 데이터 소스   : MySQL / BigQuery / Looker / Kafka / GCS / ES — catalog_assets 를 소스 family 로
                     묶어 컨테이너(데이터베이스 / 데이터셋 / 서비스 / 버킷 / 클러스터) 목록 제공.
                     컨테이너→테이블 드릴다운.
  🔄 데이터 파이프라인: 적재(Embulk MySQL→BQ) / 변환(BigQuery 예약쿼리) — 컨테이너 없이
                     "잡 목록" 으로 바로 드릴다운. 카운트만 경량 요약하고 상세는 클릭 시 로드.

embulk_job/scheduled query 는 자산(테이블)이 아니라 파이프라인이므로 데이터 소스
컨테이너 집계에서는 제외하고, 데이터 파이프라인 축에서 별도로 다룬다.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from google.cloud import bigquery

from .client import catalog_table, get_client

_log = logging.getLogger("discovery.overview")

# 데이터 소스 family. (source, label, asset_type 매처)
# embulk_job 등 매처에 걸리지 않는 asset_type 은 의도적으로 제외된다(파이프라인 축에서 처리).
# kafka/gcs/es 는 로그 파이프라인 자산(airflow-dags Z017 task_collect_log_pipeline) — BQ 적재 이전 구간.
# app_service(서비스)·app_container(생산 컨테이너)는 데이터 소스가 아니라 리니지의 앞단 노드라 소스로 두지 않는다.
SOURCE_FAMILIES: list[tuple[str, str, Callable[[str], bool]]] = [
    ("mysql", "MySQL Database", lambda t: t.startswith("mysql")),
    ("bigquery", "BigQuery", lambda t: t.startswith("bq_")),
    ("looker", "Looker", lambda t: t.startswith("looker")),
    ("kafka", "Kafka Topic", lambda t: t == "kafka_topic"),
    ("gcs", "Cloud Storage", lambda t: t == "gcs_path"),
    ("es", "Elasticsearch", lambda t: t == "es_index"),
]

# 컨테이너 하위 테이블 나열 시 기본/최대 반환 수.
DEFAULT_TABLE_LIMIT = 100
MAX_TABLE_LIMIT = 500

# source 키 → asset_type 접두사 (테이블 목록을 해당 소스로 한정).
# 동명의 MySQL DB 와 BQ dataset 이 섞이는 것을 막는다.
_FAMILY_SQL_PREFIX = {"mysql": "mysql", "bigquery": "bq_", "looker": "looker",
                      "kafka": "kafka_", "gcs": "gcs_", "es": "es_"}
_SOURCE_ALIASES = {"db": "mysql", "mysql": "mysql", "bq": "bigquery",
                   "bigquery": "bigquery", "looker": "looker",
                   "kafka": "kafka", "topic": "kafka", "gcs": "gcs", "storage": "gcs",
                   "es": "es", "elasticsearch": "es", "opensearch": "es"}

# 소스별 컨테이너 단위. (container_kind, 컨테이너 이름을 만드는 함수(project_or_account, namespace))
#   kafka: 서비스(namespace) — 토픽 자산의 namespace 에 귀속 서비스가 들어 있다
#   gcs  : 버킷(project_or_account) — namespace(최상위 prefix)로 나누면 컨테이너가 경로 수만큼 늘어난다
#   es   : ES 클러스터(project_or_account)
# list_container 의 WHERE 가 namespace / project_or_account / "acct.ns" 를 모두 받으므로 그대로 조회된다.
_CONTAINER_UNIT: dict[str, tuple[str, Callable[[str, str], str]]] = {
    "mysql": ("database", lambda acct, ns: ns),
    "bigquery": ("dataset", lambda acct, ns: f"{acct}.{ns}"),
    "looker": ("datasource", lambda acct, ns: f"{acct}.{ns}"),
    "kafka": ("service", lambda acct, ns: ns),
    "gcs": ("bucket", lambda acct, ns: acct),
    "es": ("cluster", lambda acct, ns: acct),
}

# 자산 목록에서 숨길 테이블:
#  - LOAD_TEMP_<uuid>_... : Embulk 적재 과정의 임시 테이블
#  - _ 로 시작하는 테이블  : 백업/내부용(예: _user_accounts_old) — 실제 자산 아님
# overview 카운트 / 테이블 목록 양쪽에 동일 적용.
TEMP_TABLE_PREFIX = "LOAD_TEMP_"

# 수집 대상에서 제외한 데이터셋. airflow-dags `Z017_discovery_catalog_daily.py` 의
# `EXCLUDED_DATASETS` 와 같은 값이다 — 한쪽만 고치지 말 것.
# 적재 측은 수집을 막고(`${DATASET_EXCLUDE:...}`) 남은 행을 매일 정리하지만
# (`transform/excluded_datasets_prune.sql`), 그 정리가 실패·지연돼도 조회 결과에는
# 안 나오도록 여기서 한 번 더 거른다.
EXCLUDED_DATASETS: dict[str, tuple[str, ...]] = {
    "prod-project": ("airflow_test",),
}

_EXCLUDE_DATASETS_SQL = "".join(
    " AND NOT (project_or_account = '{}' AND namespace IN ({}))".format(
        proj, ", ".join(f"'{d}'" for d in datasets)
    )
    for proj, datasets in EXCLUDED_DATASETS.items()
)

_EXCLUDE_TEMP_SQL = (
    f"NOT STARTS_WITH(name, '{TEMP_TABLE_PREFIX}') "
    "AND NOT STARTS_WITH(name, '_')"
    + _EXCLUDE_DATASETS_SQL
)


def _exclude_shard_members_sql() -> str:
    """날짜 샤딩 개별 테이블(bq_table)을 제외하는 WHERE 조건.

    개별 테이블 이름의 끝 `_<숫자>` 를 `_*` 로 치환했을 때 같은
    project/namespace 에 실제 bq_sharded_group(`prefix_*`)이 존재하면 그
    테이블은 샤드 멤버로 보고 제외한다 (목록에는 샤딩 그룹만 노출).
    단순 날짜 regex 보다 오탐이 없다 — 실제 그룹이 있는 경우만 제외.
    """
    tbl = catalog_table("catalog_assets")
    return (
        "NOT (asset_type = 'bq_table' AND "
        "CONCAT(project_or_account, '|', namespace, '|', "
        "REGEXP_REPLACE(name, r'_[0-9]+$', '_*')) IN "
        f"(SELECT CONCAT(project_or_account, '|', namespace, '|', name) "
        f"FROM {tbl} WHERE asset_type = 'bq_sharded_group'))"
    )


def _family_of(asset_type: str) -> Optional[str]:
    for source, _label, match in SOURCE_FAMILIES:
        if match(asset_type or ""):
            return source
    return None


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


def _data_sources(client: bigquery.Client) -> list[dict[str, Any]]:
    """📦 데이터 소스 축 — MySQL/BigQuery/Looker/Kafka/GCS/ES 컨테이너 목록."""
    sql = f"""
    SELECT asset_type, project_or_account, namespace, COUNT(*) AS asset_count
    FROM {catalog_table('catalog_assets')}
    WHERE {_EXCLUDE_TEMP_SQL}
      AND {_exclude_shard_members_sql()}
    GROUP BY asset_type, project_or_account, namespace
    """
    rows = [dict(r) for r in client.query(sql).result()]

    # source -> { container: {"project_or_account", "namespace", "asset_count"} }
    # 소스마다 컨테이너 단위가 달라(_CONTAINER_UNIT) 여러 (acct, ns) 가 한 컨테이너로 합쳐질 수 있다.
    grouped: dict[str, dict[str, dict[str, Any]]] = {s: {} for s, _, _ in SOURCE_FAMILIES}
    for r in rows:
        source = _family_of(r["asset_type"])
        if source is None:  # embulk_job 등 — 데이터 소스 축에서 제외(파이프라인 축에서 처리)
            continue
        acct, ns = r["project_or_account"], r["namespace"]
        name = _CONTAINER_UNIT[source][1](acct, ns)
        c = grouped[source].setdefault(
            name, {"project_or_account": acct, "namespace": ns, "asset_count": 0}
        )
        if c["namespace"] != ns:  # 합쳐진 컨테이너 — 단일 namespace 가 아니다
            c["namespace"] = None
        c["asset_count"] += int(r["asset_count"])

    sources: list[dict[str, Any]] = []
    for source, label, _match in SOURCE_FAMILIES:
        buckets = grouped[source]
        containers = [
            {"container": name, "source": source, **c}
            for name, c in buckets.items()
        ]
        # 컨테이너 탐색 편의를 위해 이름 ABC 순 정렬.
        containers.sort(key=lambda c: c["container"].lower())
        entry: dict[str, Any] = {
            "source": source,
            "label": label,
            "category": "data_source",
            "container_kind": _CONTAINER_UNIT.get(source, ("container",))[0],
            "total_assets": sum(c["asset_count"] for c in buckets.values()),
            "container_count": len(containers),
            "containers": containers,
        }
        if not containers:
            entry["note"] = "아직 카탈로그에 적재된 자산이 없습니다."
        sources.append(entry)
    return sources


def _data_pipelines(client: bigquery.Client) -> list[dict[str, Any]]:
    """🔄 데이터 파이프라인 축 — 적재(Embulk) / 변환(예약쿼리).

    카운트만 경량 집계하고(첫 호출을 가볍게 유지), 잡 목록/verdict 같은 상세는
    각 파이프라인 클릭 시 전용 도구로 로드한다. 카운트 조회가 실패해도(권한/audit)
    overview 전체가 깨지지 않도록 None 으로 폴백한다.
    """
    # 지연 import — 순환 의존 방지(embulk/scheduled 는 client 만 공유).
    from .embulk import ingestion_job_count
    from .scheduled import scheduled_query_count

    def _safe(fn, label: str) -> Optional[int]:
        try:
            return fn(client=client)
        except Exception as e:  # 권한/audit 스캔 실패 — 카운트 생략
            _log.warning("파이프라인 카운트 실패(%s): %s", label, e)
            return None

    return [
        {
            "pipeline": "ingestion",
            "label": "적재 (MySQL → BigQuery)",
            "category": "data_pipeline",
            "kind": "embulk",
            "description": "Embulk 로 MySQL 원본을 BigQuery 로 적재하는 잡",
            "job_count": _safe(ingestion_job_count, "ingestion"),
            "tool": "discovery_ingestion_jobs",
            "detail_tool": "discovery_ingestion_info",
        },
        {
            "pipeline": "transform",
            "label": "변환 (BigQuery 예약쿼리)",
            "category": "data_pipeline",
            "kind": "scheduled_query",
            "description": "예약쿼리가 변환해 destination 테이블을 생성하는 잡 (정리 대상 판정 포함)",
            "job_count": _safe(scheduled_query_count, "transform"),
            "tool": "discovery_scheduled_queries",
            "detail_tool": "discovery_scheduled_query_detail",
        },
    ]


def overview(client: Optional[bigquery.Client] = None) -> dict[str, Any]:
    """조회 가능한 자산을 2분류(데이터 소스 / 데이터 파이프라인)로 요약.

    Returns:
        {
          "data_sources": [
            {"source": "mysql", "label": "MySQL Database", "category": "data_source",
             "container_kind": "database", "total_assets": N,
             "containers": [{"container": "<db>", "project_or_account": ...,
                             "namespace": ..., "asset_count": M}, ...]},
            {"source": "bigquery", ...}, {"source": "looker", ...},
          ],
          "data_pipelines": [
            {"pipeline": "ingestion", "label": "적재 (MySQL → BigQuery)",
             "kind": "embulk", "job_count": N, "tool": "discovery_ingestion_jobs", ...},
            {"pipeline": "transform", "label": "변환 (BigQuery 예약쿼리)",
             "kind": "scheduled_query", "job_count": M,
             "tool": "discovery_scheduled_queries", ...},
          ],
          "next": "...",
        }
    """
    if client is None:
        client = get_client()
    return {
        "data_sources": _data_sources(client),
        "data_pipelines": _data_pipelines(client),
        "next": (
            "데이터 소스는 컨테이너를 클릭해 테이블까지 드릴다운하고, "
            "데이터 파이프라인은 적재/변환을 클릭해 잡 목록을 봅니다."
        ),
    }


def list_container(
    container: str,
    source: str = "",
    limit: int = DEFAULT_TABLE_LIMIT,
    client: Optional[bigquery.Client] = None,
) -> dict[str, Any]:
    """컨테이너(데이터베이스 / 데이터셋) 하위 테이블 목록.

    Args:
        container: MySQL DB 명, BigQuery "project.dataset" / 데이터셋명,
            Kafka 서비스, GCS 버킷, ES 클러스터.
        source: 소스 키(mysql/bigquery/looker/kafka/gcs/es). 주면 그 소스로 한정해 동명의
            컨테이너 혼재(MySQL DB ↔ BQ dataset, 서비스 ↔ dataset 등)를 막는다.
        limit: 최대 반환 테이블 수 (1..500, 기본 100).
    """
    if client is None:
        client = get_client()
    limit = min(max(int(limit), 1), MAX_TABLE_LIMIT)

    params = [
        bigquery.ScalarQueryParameter("c", "STRING", container),
        bigquery.ScalarQueryParameter("limit", "INT64", limit),
    ]
    family_clause = ""
    prefix = _FAMILY_SQL_PREFIX.get(_SOURCE_ALIASES.get(source.strip().lower(), ""))
    if prefix:
        family_clause = " AND STARTS_WITH(asset_type, @prefix)"
        params.append(bigquery.ScalarQueryParameter("prefix", "STRING", prefix))

    sql = f"""
    SELECT asset_id, asset_type, project_or_account, namespace, name,
           display_name, last_modified_at
    FROM {catalog_table('catalog_assets')}
    WHERE (namespace = @c
           OR project_or_account = @c
           OR CONCAT(project_or_account, '.', namespace) = @c)
      AND {_EXCLUDE_TEMP_SQL}
      AND {_exclude_shard_members_sql()}{family_clause}
    ORDER BY name
    LIMIT @limit
    """
    job_config = bigquery.QueryJobConfig(query_parameters=params)
    rows = [_serialize(dict(r)) for r in client.query(sql, job_config=job_config).result()]
    # overview 제외 대상(embulk_job 등)은 테이블 목록에서도 숨긴다.
    tables = [r for r in rows if _family_of(r["asset_type"]) is not None]
    return {
        "container": container,
        "table_count": len(tables),
        "limit": limit,
        "tables": tables,
    }
