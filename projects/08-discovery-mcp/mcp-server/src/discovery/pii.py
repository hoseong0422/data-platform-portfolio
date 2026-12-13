"""discovery.pii_candidates — PII 후보 컬럼 + 검토 상태."""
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


def pii_candidates(
    status: str = "candidate",
    pattern: Optional[str] = None,
    limit: int = 200,
    client: Optional[bigquery.Client] = None,
) -> list[dict[str, Any]]:
    """PII 후보 컬럼 목록.

    Args:
        status: 'candidate' | 'confirmed' | 'dismissed' | 'all'.
        pattern: 매칭된 패턴명 필터 (예: 'email'). None 이면 전체.
        limit: 최대 행 수.

    Returns:
        [{asset_id, column_name, status, matched_pattern, reviewer,
          reviewed_at, last_detected_at}, ...]
    """
    if client is None:
        client = get_client()
    limit = max(1, min(int(limit), 1000))

    where = []
    params: list = [bigquery.ScalarQueryParameter("lim", "INT64", limit)]
    if status != "all":
        where.append("status = @status")
        params.append(bigquery.ScalarQueryParameter("status", "STRING", status))
    if pattern:
        where.append("matched_pattern = @pattern")
        params.append(bigquery.ScalarQueryParameter("pattern", "STRING", pattern))
    where_clause = "WHERE " + " AND ".join(where) if where else ""

    sql = f"""
    SELECT
      asset_id, column_name, status, matched_pattern,
      reviewer, reviewed_at, first_detected_at, last_detected_at, note
    FROM {catalog_table('catalog_pii_review')}
    {where_clause}
    ORDER BY last_detected_at DESC NULLS LAST
    LIMIT @lim
    """
    job_config = bigquery.QueryJobConfig(query_parameters=params)
    rows = client.query(sql, job_config=job_config).result()
    return [_serialize(dict(r)) for r in rows]
