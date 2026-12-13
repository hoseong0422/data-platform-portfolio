"""discovery.staleness — 오래 갱신되지 않은 자산."""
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


def staleness(
    threshold_days: int = 30,
    asset_types: Optional[list[str]] = None,
    limit: int = 100,
    client: Optional[bigquery.Client] = None,
) -> list[dict[str, Any]]:
    """last_modified_at 기준으로 threshold_days 이상 갱신 안 된 자산.

    Returns:
        [{asset_id, asset_type, last_modified_at, last_seen_at,
          owners, days_stale}, ...]  — 가장 오래된 순.
    """
    if client is None:
        client = get_client()
    threshold_days = max(1, int(threshold_days))
    limit = max(1, min(int(limit), 500))

    type_filter = ""
    params: list = [
        bigquery.ScalarQueryParameter("th_days", "INT64", threshold_days),
        bigquery.ScalarQueryParameter("lim", "INT64", limit),
    ]
    if asset_types:
        type_filter = " AND asset_type IN UNNEST(@types)"
        params.append(
            bigquery.ArrayQueryParameter("types", "STRING", list(asset_types))
        )

    sql = f"""
    SELECT
      asset_id, asset_type, display_name, owners,
      last_modified_at, last_seen_at,
      TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), last_modified_at, DAY) AS days_stale
    FROM {catalog_table('catalog_assets')}
    WHERE last_modified_at < TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @th_days DAY)
    {type_filter}
    ORDER BY last_modified_at ASC NULLS FIRST
    LIMIT @lim
    """
    job_config = bigquery.QueryJobConfig(query_parameters=params)
    rows = client.query(sql, job_config=job_config).result()
    return [_serialize(dict(r)) for r in rows]
