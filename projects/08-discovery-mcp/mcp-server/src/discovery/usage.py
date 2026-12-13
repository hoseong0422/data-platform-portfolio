"""discovery.who_uses — 자산을 참조한 사용자/잡 TOP N."""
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


def who_uses(
    asset_id: str,
    since_days: int = 30,
    limit: int = 20,
    client: Optional[bigquery.Client] = None,
) -> list[dict[str, Any]]:
    """asset_id 를 referenced_tables 로 참조한 사용자 TOP N (호출 횟수 기준).

    asset_id 형식은 BQ 의 `{project}.{dataset}.{table}` 만 의미가 있다
    (catalog_audit_jobs 가 BQ job 만 추적).

    Returns:
        [{user_email, job_count, last_used_at, total_bytes}, ...]
    """
    if client is None:
        client = get_client()
    since_days = max(1, int(since_days))
    limit = max(1, min(int(limit), 100))

    sql = f"""
    SELECT
      user_email,
      COUNT(*) AS job_count,
      MAX(creation_time) AS last_used_at,
      SUM(IFNULL(total_bytes_processed, 0)) AS total_bytes
    FROM {catalog_table('catalog_audit_jobs')}
    WHERE DATE(creation_time, 'Asia/Seoul') >=
          DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL @days DAY)
      AND EXISTS (
        SELECT 1 FROM UNNEST(referenced_tables) r
        WHERE FORMAT('%s.%s.%s', r.project_id, r.dataset_id, r.table_id) = @asset_id
      )
      AND user_email IS NOT NULL
    GROUP BY user_email
    ORDER BY job_count DESC
    LIMIT @lim
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("asset_id", "STRING", asset_id),
            bigquery.ScalarQueryParameter("days", "INT64", since_days),
            bigquery.ScalarQueryParameter("lim", "INT64", limit),
        ]
    )
    rows = client.query(sql, job_config=job_config).result()
    return [_serialize(dict(r)) for r in rows]
