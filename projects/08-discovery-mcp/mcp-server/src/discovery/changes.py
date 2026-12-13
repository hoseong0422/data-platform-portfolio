"""discovery.recent_changes — 최근 변경 자산 + 컬럼 변경 이력."""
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


def recent_changes(
    since_days: int = 7,
    asset_types: Optional[list[str]] = None,
    limit: int = 50,
    client: Optional[bigquery.Client] = None,
) -> dict[str, Any]:
    """최근 N일간 변경된 자산(메타) + 컬럼 변경 이력.

    Returns:
        {
          "assets_modified": [{asset_id, asset_type, last_modified_at}, ...],
          "column_changes": [{asset_id, column_name, change_type, ..., observed_at}, ...]
        }
    """
    if client is None:
        client = get_client()
    since_days = max(1, int(since_days))
    limit = max(1, min(int(limit), 500))

    asset_filter = ""
    params_assets: list = [
        bigquery.ScalarQueryParameter("days", "INT64", since_days),
        bigquery.ScalarQueryParameter("lim", "INT64", limit),
    ]
    if asset_types:
        asset_filter = " AND asset_type IN UNNEST(@types)"
        params_assets.append(
            bigquery.ArrayQueryParameter("types", "STRING", list(asset_types))
        )

    assets_sql = f"""
    SELECT asset_id, asset_type, display_name, last_modified_at, last_seen_at
    FROM {catalog_table('catalog_assets')}
    WHERE last_modified_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
    {asset_filter}
    ORDER BY last_modified_at DESC
    LIMIT @lim
    """
    assets = [
        _serialize(dict(r))
        for r in client.query(
            assets_sql, job_config=bigquery.QueryJobConfig(query_parameters=params_assets)
        ).result()
    ]

    hist_sql = f"""
    SELECT
      asset_id, column_name, change_type, before_value, after_value,
      evidence_user, observed_at
    FROM {catalog_table('catalog_columns_history')}
    WHERE observed_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
    ORDER BY observed_at DESC
    LIMIT @lim
    """
    hist = [
        _serialize(dict(r))
        for r in client.query(
            hist_sql,
            job_config=bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("days", "INT64", since_days),
                    bigquery.ScalarQueryParameter("lim", "INT64", limit),
                ]
            ),
        ).result()
    ]

    return {"assets_modified": assets, "column_changes": hist}
