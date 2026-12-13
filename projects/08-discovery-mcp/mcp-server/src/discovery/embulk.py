"""discovery.embulk — 테이블의 MySQL→BigQuery 적재(Embulk) 정보 조회.

`catalog_embulk_configs`(테이블 단위 적재 설정) + `catalog_assets`(target 의
last_modified_at = 최근 적재 시각 proxy) 을 조합해, 특정 BQ 테이블이 어떤 소스
테이블에서 어떤 쿼리·주기·방식으로 적재되는지 반환한다.

주의: 적재 "수행 시간(duration)" 자체는 카탈로그에 없다. 대신
 - schedule_kind  : 적재 주기(daily 등)
 - last_loaded_at : target 테이블 최근 갱신(=최근 적재) 시각
 로 근사한다.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from google.cloud import bigquery

from .client import catalog_table, get_client

# 날짜 샤드 suffix: `_*`(그룹) 또는 `_YYYYMMDD`/`_YYYYMMDDHH`/`_YYYY`(개별 샤드).
# 적재 설정(catalog_embulk_configs)은 샤드 타깃을 `<base>_*` 로 저장하므로,
# 어떤 형태로 들어와도 `<base>_*` 그룹으로도 매칭되게 한다.
_SHARD_SUFFIX_RE = re.compile(r"(_\*|_\d{4,})$")


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


def ingestion_job_count(client: Optional[bigquery.Client] = None) -> int:
    """적재(Embulk) 잡(=설정된 target) 개수만 경량 조회.

    overview 파이프라인 카운트용. 실패 시 0 (overview 가 깨지지 않게).
    """
    if client is None:
        client = get_client()
    sql = f"SELECT COUNT(*) AS c FROM {catalog_table('catalog_embulk_configs')}"
    rows = list(client.query(sql).result())
    return int(rows[0]["c"]) if rows else 0


def ingestion_jobs(
    limit: int = 500,
    client: Optional[bigquery.Client] = None,
) -> dict[str, Any]:
    """적재(Embulk) 잡 목록 — MySQL→BigQuery 적재 설정 전체.

    각 행은 소스(alias.table) → target(project.dataset.table) 1:1 적재 설정.
    행 클릭 시 target 으로 discovery_ingestion_info 상세를 부른다.

    Returns:
        {"count": N, "jobs": [{dag_id, service_code, source, target,
            schedule_kind, mode}, ...]}  — target 순 정렬.
    """
    if client is None:
        client = get_client()
    limit = max(1, min(int(limit), 2000))
    sql = f"""
    SELECT
      e.dag_id, e.service_code, e.schedule_kind, e.mode,
      e.source_db_alias, e.source_table,
      e.target_project, e.target_dataset, e.target_table
    FROM {catalog_table('catalog_embulk_configs')} e
    ORDER BY e.target_project, e.target_dataset, e.target_table
    LIMIT @limit
    """
    jc = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("limit", "INT64", limit)]
    )
    rows = [_serialize(dict(r)) for r in client.query(sql, job_config=jc).result()]
    jobs = [
        {
            "dag_id": r["dag_id"],
            "service_code": r["service_code"],
            "schedule_kind": r["schedule_kind"],
            "mode": r["mode"],
            "source": f"{r['source_db_alias']}.{r['source_table']}",
            "target": f"{r['target_project']}.{r['target_dataset']}.{r['target_table']}",
        }
        for r in rows
    ]
    return {"count": len(jobs), "jobs": jobs}


def ingestion_info(
    table: str,
    client: Optional[bigquery.Client] = None,
) -> dict[str, Any]:
    """테이블의 Embulk 적재 정보를 반환.

    Args:
        table: 대상 BQ 테이블. "project.dataset.table" / "dataset.table" / "table"
            중 아무 형태나 허용 (점 개수로 판별).

    Returns:
        {"query": <입력>, "count": N, "ingestions": [
            {dag_id, config_path, schedule_kind, source, target,
             load_mode{full_scan, single_table, mode, partitioning},
             custom_query, last_loaded_at}, ...]}
    """
    if client is None:
        client = get_client()

    parts = table.strip().strip("`").split(".")
    if len(parts) >= 3:
        proj, ds, tbl = parts[-3], parts[-2], parts[-1]
    elif len(parts) == 2:
        proj, ds, tbl = None, parts[0], parts[1]
    else:
        proj, ds, tbl = None, None, parts[-1]

    # 샤드 그룹(`_*`)·개별 날짜 샤드(`_YYYYMMDD`)·base 어느 형태로 들어와도
    # 저장된 `<base>_*` 타깃과 매칭되도록 그룹 형태도 함께 조회한다.
    group = _SHARD_SUFFIX_RE.sub("", tbl) + "_*"
    where = ["(e.target_table = @tbl OR e.target_table = @grp)"]
    params: list[Any] = [
        bigquery.ScalarQueryParameter("tbl", "STRING", tbl),
        bigquery.ScalarQueryParameter("grp", "STRING", group),
    ]
    if ds:
        where.append("e.target_dataset = @ds")
        params.append(bigquery.ScalarQueryParameter("ds", "STRING", ds))
    if proj:
        where.append("e.target_project = @proj")
        params.append(bigquery.ScalarQueryParameter("proj", "STRING", proj))

    sql = f"""
    SELECT
      e.dag_id, e.config_path, e.schedule_kind, e.service_code,
      e.source_db_alias, e.source_table,
      e.target_project, e.target_dataset, e.target_table,
      e.full_scan, e.single_table, e.mode, e.partitioning,
      e.custom_query,
      -- 적재 시각은 항상 KST(Asia/Seoul) 기준으로 반환.
      -- 날짜 샤드 타깃(`<base>_*`)은 그룹 자산에 last_modified 가 없으므로
      -- 샤드 멤버(bq_table)들의 MAX(last_modified) 를 최근 적재 시각으로 사용한다.
      FORMAT_TIMESTAMP('%Y-%m-%d %H:%M:%S',
        CASE
          WHEN ENDS_WITH(e.target_table, '_*') THEN (
            SELECT MAX(s.last_modified_at)
            FROM {catalog_table('catalog_assets')} s
            WHERE s.asset_type = 'bq_table'
              AND STARTS_WITH(
                s.asset_id,
                CONCAT(e.target_project, '.', e.target_dataset, '.',
                       REGEXP_REPLACE(e.target_table, r'\\*$', ''))
              )
          )
          ELSE (
            SELECT a.last_modified_at
            FROM {catalog_table('catalog_assets')} a
            WHERE a.asset_id = CONCAT(e.target_project, '.', e.target_dataset, '.', e.target_table)
          )
        END,
        'Asia/Seoul') AS last_loaded_at_kst
    FROM {catalog_table('catalog_embulk_configs')} e
    WHERE {' AND '.join(where)}
    ORDER BY e.target_project, e.target_dataset, e.target_table
    """
    rows = [_serialize(dict(r)) for r in client.query(
        sql, job_config=bigquery.QueryJobConfig(query_parameters=params)
    ).result()]

    ingestions = [
        {
            "dag_id": r["dag_id"],
            "config_path": r["config_path"],
            "schedule_kind": r["schedule_kind"],
            "service_code": r["service_code"],
            "source": f"{r['source_db_alias']}.{r['source_table']}",
            "target": f"{r['target_project']}.{r['target_dataset']}.{r['target_table']}",
            "load_mode": {
                "full_scan": r["full_scan"],
                "single_table": r["single_table"],
                "mode": r["mode"],
                "partitioning": r["partitioning"],
            },
            "custom_query": r["custom_query"],
            "last_loaded_at": f"{r['last_loaded_at_kst']} KST" if r["last_loaded_at_kst"] else None,
        }
        for r in rows
    ]
    return {"query": table, "count": len(ingestions), "ingestions": ingestions}
