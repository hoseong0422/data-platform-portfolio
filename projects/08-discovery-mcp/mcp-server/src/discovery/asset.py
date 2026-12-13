"""discovery.get_asset — 자산 상세 + 컬럼 + 컬럼 이력 + 최근 lineage."""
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


def get_asset(
    asset_id: str,
    history_limit: int = 50,
    lineage_limit: int = 5,
    client: Optional[bigquery.Client] = None,
) -> dict[str, Any]:
    """자산 상세 + 컬럼 + 컬럼 변경 이력 + 최근 lineage 묶음 반환.

    Returns:
        {
          "asset": {...} | None,
          "columns": [...],
          "column_history": [...],
          "lineage_recent": [...]
        }
    """
    if client is None:
        client = get_client()

    # 1. 자산 메타
    asset_sql = f"""
    SELECT
      asset_id, asset_type, display_name, project_or_account, namespace, name,
      owners, tags, description, url, metadata,
      JSON_VALUE(metadata, '$.owner_basis')  AS owner_basis,
      JSON_VALUE(metadata, '$.owner_source') AS owner_source,
      first_seen_at, last_seen_at, last_modified_at
    FROM {catalog_table('catalog_assets')}
    WHERE asset_id = @asset_id
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("asset_id", "STRING", asset_id)]
    )
    asset_rows = list(client.query(asset_sql, job_config=job_config).result())
    asset = _serialize(dict(asset_rows[0])) if asset_rows else None

    # 2. 컬럼
    cols_sql = f"""
    SELECT
      column_name, ordinal_position, data_type, is_nullable,
      is_partitioning_column, clustering_ordinal_position, description
    FROM {catalog_table('catalog_columns')}
    WHERE asset_id = @asset_id
    ORDER BY ordinal_position
    """
    cols = [
        _serialize(dict(r))
        for r in client.query(cols_sql, job_config=job_config).result()
    ]

    # 3. 컬럼 변경 이력
    hist_sql = f"""
    SELECT
      column_name, change_type, before_value, after_value,
      evidence_user, evidence_job_id, observed_at
    FROM {catalog_table('catalog_columns_history')}
    WHERE asset_id = @asset_id
    ORDER BY observed_at DESC
    LIMIT @lim
    """
    hist_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("asset_id", "STRING", asset_id),
            bigquery.ScalarQueryParameter("lim", "INT64", int(history_limit)),
        ]
    )
    hist = [
        _serialize(dict(r))
        for r in client.query(hist_sql, job_config=hist_config).result()
    ]

    # 4. 최근 lineage (in/out 합)
    lin_sql = f"""
    SELECT src_asset_id, dst_asset_id, relation, user_email, observed_at
    FROM {catalog_table('catalog_lineage')}
    WHERE src_asset_id = @asset_id OR dst_asset_id = @asset_id
    ORDER BY observed_at DESC
    LIMIT @lim
    """
    lin_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("asset_id", "STRING", asset_id),
            bigquery.ScalarQueryParameter("lim", "INT64", int(lineage_limit)),
        ]
    )
    lineage_recent = [
        _serialize(dict(r))
        for r in client.query(lin_sql, job_config=lin_config).result()
    ]

    return {
        "asset": asset,
        "columns": cols,
        "column_history": hist,
        "lineage_recent": lineage_recent,
    }
