"""discovery_ingestion_info 도구 — 테이블의 MySQL→BigQuery 적재(Embulk) 정보.

순수 JSON 반환 (모델이 적재 쿼리·주기·최근 적재 시각 등을 답변에 활용).
"""
from __future__ import annotations

from typing import Any

from dashboards.server import mcp
from discovery.embulk import ingestion_info, ingestion_jobs


@mcp.tool
def discovery_ingestion_jobs() -> list[dict[str, Any]]:
    """적재(MySQL→BigQuery Embulk) 잡 목록을 반환한다.

    각 행은 소스(source: alias.table) → 대상(target: project.dataset.table) 적재
    설정 1건. 특정 적재 잡의 쿼리/주기/최근 적재 시각이 궁금하면 그 행의 target 을
    discovery_ingestion_info 에 넘겨 상세를 본다. "적재 파이프라인 / 적재 잡 목록"
    질문에 사용.
    """
    return ingestion_jobs()["jobs"]


@mcp.tool
def discovery_ingestion_info(table: str) -> dict[str, Any]:
    """테이블이 어떻게 적재되는지(MySQL→BigQuery Embulk) 정보를 반환한다.

    소스 테이블, 적재 쿼리(custom_query), 적재 주기(schedule_kind), 적재 방식
    (full_scan/single_table/partitioning), 최근 적재 시각(last_loaded_at, target
    last_modified 기준)을 알려준다. "이 테이블 적재 쿼리/시간/주기" 류 질문에 사용.

    Args:
        table: 대상 BQ 테이블. "project.dataset.table" / "dataset.table" / "table".
    """
    return ingestion_info(table)
