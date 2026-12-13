"""discovery.search — BQ SEARCH INDEX 기반 자산 검색."""
from __future__ import annotations

import re
from typing import Any, Optional

from google.cloud import bigquery

from .client import catalog_table, get_client

DEFAULT_LIMIT = 20
MAX_LIMIT = 100

# 검색어 전체가 이메일 1개인지 판정 (앞뒤 공백 제외, 중간 공백 없음)
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def owner_label_from_email(email: str) -> str:
    """이메일을 catalog_assets.owners 의 라벨형 값으로 바꾼다.

    airflow-dags Z018 merge_owner_history.sql 의 변환식과 1:1 로 맞춘다. 한쪽만 바꾸면 owner 검색이 어긋난다.
      SUBSTR(REGEXP_REPLACE(REPLACE(LOWER(SPLIT(email,'@')[OFFSET(0)]),'.','_'), r'[^a-z0-9_-]','_'), 1, 63)
    """
    local = email.split("@")[0].lower().replace(".", "_")
    return re.sub(r"[^a-z0-9_-]", "_", local)[:63]


def owner_label_for_query(query: str) -> Optional[str]:
    """검색어 전체가 이메일 1개이면 owner 라벨을, 아니면 None 을 돌려준다.

    이메일과 다른 단어를 섞은 검색어는 owner 검색으로 다루지 않는다(일반 SEARCH 그대로).
    """
    q = (query or "").strip()
    if not _EMAIL_RE.match(q):
        return None
    return owner_label_from_email(q) or None


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in row.items():
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def search(
    query: str,
    asset_types: Optional[list[str]] = None,
    limit: int = DEFAULT_LIMIT,
    client: Optional[bigquery.Client] = None,
) -> list[dict[str, Any]]:
    """카탈로그 자산을 BQ SEARCH INDEX 로 검색.

    검색어 전체가 이메일 1개이면 owner 라벨(owner_label_for_query)로 바꿔
    owners 가 정확히 일치하는 자산을 먼저, 그 뒤에 원래 검색어의 SEARCH 결과를 돌려준다.
    검색어에 '-' 가 있으면 SEARCH 가 파싱 오류를 내므로 owner 일치 자산만 돌려준다.

    Args:
        query: 자유 텍스트 쿼리 (asset_id / display_name / description / tags / owners 매칭).
        asset_types: 필터링할 자산 타입 리스트. None 이면 전체.
        limit: 반환 행 수 (1..100).

    Returns:
        [{asset_id, asset_type, display_name, project_or_account, namespace,
          name, owners, tags, description, url, last_modified_at, last_seen_at}, ...]
    """
    if client is None:
        client = get_client()
    limit = min(max(int(limit), 1), MAX_LIMIT)

    sql, params = build_search_sql(query, asset_types, limit)

    job_config = bigquery.QueryJobConfig(query_parameters=params)
    rows = client.query(sql, job_config=job_config).result()
    return [_serialize(dict(r)) for r in rows]


def build_search_sql(
    query: str,
    asset_types: Optional[list[str]],
    limit: int,
) -> tuple[str, list[bigquery.query._AbstractQueryParameter]]:
    """search() 가 실행할 SQL 과 파라미터를 만든다 (BQ 호출 없음, 테스트용으로 분리)."""
    owner = owner_label_for_query(query)
    search_expr = "SEARCH((asset_id, display_name, description, tags, owners), @query)"

    params: list[bigquery.query._AbstractQueryParameter] = []
    if owner is None:
        where = search_expr
        order = "last_modified_at DESC NULLS LAST"
        params.append(bigquery.ScalarQueryParameter("query", "STRING", query))
    else:
        if "-" in query:
            where = "@owner IN UNNEST(owners)"
        else:
            where = f"(@owner IN UNNEST(owners) OR {search_expr})"
            params.append(bigquery.ScalarQueryParameter("query", "STRING", query))
        order = "(@owner IN UNNEST(owners)) DESC, last_modified_at DESC NULLS LAST"
        params.append(bigquery.ScalarQueryParameter("owner", "STRING", owner))

    sql = f"""
    SELECT
      asset_id, asset_type, display_name, project_or_account, namespace, name,
      owners, tags, description, url,
      last_modified_at, last_seen_at
    FROM {catalog_table('catalog_assets')}
    WHERE {where}
    """
    if asset_types:
        sql += " AND asset_type IN UNNEST(@asset_types)\n"
        params.append(
            bigquery.ArrayQueryParameter("asset_types", "STRING", list(asset_types))
        )
    sql += f" ORDER BY {order} LIMIT @limit"
    params.append(bigquery.ScalarQueryParameter("limit", "INT64", limit))
    return sql, params
