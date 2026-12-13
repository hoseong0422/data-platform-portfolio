"""discovery.cost_top — 비용 상위 자산 TOP N (스캔 바이트 합계 기준)."""
from __future__ import annotations

from typing import Any, Optional

from google.cloud import bigquery

from .client import catalog_table, get_client


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in row.items():
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def cost_top(
    since_days: int = 30,
    limit: int = 20,
    client: Optional[bigquery.Client] = None,
) -> list[dict[str, Any]]:
    """최근 N일 동안 참조된 BQ 자산을 스캔 바이트 합 기준으로 정렬.

    cache_hit=FALSE 인 job 만 집계 (실제 스캔 비용).
    한 query 가 N 개 테이블을 referenced 하면 같은 비용이 N 번 카운트되므로
    "이 테이블이 들어간 query 의 총 스캔량" 의미. 정확한 분배는 v2.

    Returns:
        [{asset_id, total_bytes, total_gb, job_count, distinct_users}, ...]
    """
    if client is None:
        client = get_client()
    since_days = max(1, int(since_days))
    limit = max(1, min(int(limit), 100))

    sql = f"""
    SELECT
      FORMAT('%s.%s.%s', r.project_id, r.dataset_id, r.table_id) AS asset_id,
      SUM(IFNULL(j.total_bytes_processed, 0)) AS total_bytes,
      ROUND(SUM(IFNULL(j.total_bytes_processed, 0)) / POW(1024, 3), 2) AS total_gb,
      COUNT(*) AS job_count,
      COUNT(DISTINCT j.user_email) AS distinct_users
    FROM {catalog_table('catalog_audit_jobs')} j,
         UNNEST(j.referenced_tables) r
    WHERE DATE(j.creation_time, 'Asia/Seoul') >=
          DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL @days DAY)
      AND IFNULL(j.cache_hit, FALSE) = FALSE
    GROUP BY asset_id
    ORDER BY total_bytes DESC
    LIMIT @lim
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("days", "INT64", since_days),
            bigquery.ScalarQueryParameter("lim", "INT64", limit),
        ]
    )
    rows = client.query(sql, job_config=job_config).result()
    return [_serialize(dict(r)) for r in rows]
