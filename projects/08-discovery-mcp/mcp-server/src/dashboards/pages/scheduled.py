"""discovery_scheduled_queries / _detail 도구 — 예약쿼리 사용/정리 분석.

순수 JSON 반환. catalog_audit_jobs 만으로 예약쿼리(scheduled query)가 만드는
destination 을 논리 단위로 묶고, 그 결과물이 실제 조회되는지로 정리(cleanup)
판정을 낸다. "안 쓰이는 예약쿼리 찾아줘 / 예약쿼리 정리" 류 질문에 사용.
"""
from __future__ import annotations

from typing import Any

from dashboards.server import mcp
from discovery.scheduled import scheduled_queries, scheduled_query_detail


@mcp.tool
def discovery_scheduled_queries(since_days: int = 30, only_orphans: bool = False) -> dict[str, Any]:
    """예약쿼리(BigQuery scheduled query) 목록과 사용/정리 판정을 반환한다.

    각 예약쿼리가 만드는 destination 테이블을 논리 단위(date 샤딩 정규화)로 묶고,
    그 결과물을 비-예약쿼리 잡(사람/BI/Embulk 등)이 조회하는지로 verdict 를 낸다:
      - orphan  : 미조회 (생성만 되고 안 쓰임 → 정리 1순위)
      - low_use : 소비자 1명뿐
      - active  : 소비자 2명 이상
    "안 쓰이는 예약쿼리 / 예약쿼리 정리 / 예약쿼리 목록" 질문에 사용.

    Args:
        since_days: 분석 윈도우(일, 기본 30).
        only_orphans: True 면 정리 대상(orphan) 만 반환.
    """
    return scheduled_queries(since_days=since_days, only_orphans=only_orphans)


@mcp.tool
def discovery_scheduled_query_detail(destination: str, since_days: int = 30) -> dict[str, Any]:
    """단일 예약쿼리 상세 — 콘솔 URL, 소스 테이블, 대표 쿼리, 소비자 목록.

    destination 은 테이블명만 줘도 된다("dashboard_svc_daily_np_only_summary").
    내부에서 정규화 키(`project.dataset.table_*`)로 자동 해석한다. 결과가
    resolved=False 면 candidates 중 하나로 다시 호출한다.

    **답변 시 결과의 `url`(BigQuery 콘솔 예약쿼리 링크)을 반드시 클릭 가능한
    링크로 제시할 것** — 사용자가 바로 이동해 확인/정리할 수 있어야 한다.

    Args:
        destination: 테이블명 / `dataset.table` / `project.dataset.table[_*]`.
        since_days: 분석 윈도우(일, 기본 30).
    """
    return scheduled_query_detail(destination=destination, since_days=since_days)
