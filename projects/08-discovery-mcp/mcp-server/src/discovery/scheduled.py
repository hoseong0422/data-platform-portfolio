"""discovery.scheduled — BigQuery 예약쿼리(scheduled query) 사용/정리 분석.

catalog_audit_jobs 만으로(job_id LIKE 'scheduled_query_%') 예약쿼리가 만드는
destination 테이블을 논리 단위(date 샤딩 정규화)로 묶고, 그 결과물을 실제로
누가 조회하는지(who reads the destination)를 붙여 정리(cleanup) 판정을 낸다.

    예약쿼리(SQ) ──변환──> destination 테이블 ──조회?──> 사용자 / BI / 다른 파이프라인

verdict:
  - orphan        : 비-SQ 조회 0 + 다른 SQ 조회 0 → 완전히 죽음, 정리 1순위
  - pipeline_only : 비-SQ 조회 0 이지만 다른 예약쿼리가 소비(체인 중간 테이블)
                    → 단독 삭제 위험, 하류 체인 확인 필요
  - low_use       : 조회는 있으나 소비자(distinct user) 1명뿐 (취약)
  - active        : 소비자 2명 이상

식별: statement_type 은 신뢰 불가('SCHEDULED_QUERY' 값은 audit 에 0건) — 예약쿼리는
job_id 'scheduled_query_' prefix 로만 식별한다(Phase 0 검증). 모든 SQ run 은
destination 을 가진다(결과 테이블 저장). date 샤딩(`_YYYYMMDD`/`_YYYYMM`) destination 은
`_*` 로 정규화해 논리 1개로 묶는다 — 조회 탐지도 같은 정규화 레벨이라야 wildcard/샤드
조회를 놓치지 않는다.

이름/URL 은 audit 로그에 없다 — Track B(DTS 수집, catalog_scheduled_queries)가 생기면
join 해 보강한다. 그 전까지 display_name 은 destination 기반 합성.
"""
from __future__ import annotations

from typing import Any, Optional

from google.cloud import bigquery

from .client import catalog_table, get_client
from .dts import scheduled_query_map

# 예약쿼리 식별: job_id prefix (Phase 0 — statement_type 은 유령값이라 미사용).
_SQ_PREFIX = "scheduled_query_"

# destination/참조 테이블의 date 샤드 suffix 정규화: `_YYYYMMDD` / `_YYYYMM` → `_*`.
# (overview 의 `_[0-9]+$` 보다 좁게 6~8자리로 한정 — `table_2` 같은 비날짜 오정규화 방지)
_NORM_RE = r"_[0-9]{6,8}$"

# 소비자(distinct user) 임계 — verdict 기준.
_ACTIVE_MIN_READERS = 2


def _norm_sql(project: str, dataset: str, table: str) -> str:
    """`project.dataset.<table 정규화>` 를 만드는 SQL 식."""
    return (
        f"CONCAT({project}, '.', {dataset}, '.', "
        f"REGEXP_REPLACE({table}, r'{_NORM_RE}', '_*'))"
    )


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


def _verdict(non_sq_readers: int, non_sq_read_jobs: int, pipeline_read_jobs: int = 0) -> str:
    if non_sq_read_jobs == 0:
        return "pipeline_only" if pipeline_read_jobs > 0 else "orphan"
    if non_sq_readers < _ACTIVE_MIN_READERS:
        return "low_use"
    return "active"


def _reads_cte(audit: str, days_param: str = "@days") -> str:
    """destination 별 조회 통계 CTE.

    비-SQ 잡(사람/Embulk/Airflow/Looker 등)의 조회와 다른 예약쿼리(SQ)의 조회를
    분리 집계한다. SQ 자기 자신의 write(MERGE self-ref)는 reader 의 destination 이
    같은 테이블이면 제외해 orphan 오탐을 막는다.
    """
    tbl_norm = _norm_sql("r.project_id", "r.dataset_id", "r.table_id")
    reader_dst = _norm_sql(
        "destination_table.project_id",
        "destination_table.dataset_id",
        "destination_table.table_id",
    )
    return f"""
  reads AS (
    SELECT
      {tbl_norm}                                   AS tbl_norm,
      STARTS_WITH(job_id, '{_SQ_PREFIX}')          AS by_sq,
      {reader_dst}                                 AS reader_dst_norm,
      user_email,
      job_id,
      creation_time
    FROM {audit}, UNNEST(referenced_tables) AS r
    WHERE DATE(creation_time, 'Asia/Seoul') >=
          DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL {days_param} DAY)
      AND r.table_id IS NOT NULL
  ),
  read_agg AS (
    SELECT
      tbl_norm,
      COUNTIF(NOT by_sq)                                          AS non_sq_read_jobs,
      COUNT(DISTINCT IF(NOT by_sq, user_email, NULL))             AS non_sq_readers,
      MAX(IF(NOT by_sq, creation_time, NULL))                     AS last_non_sq_read,
      -- 다른 SQ 의 조회(체인) — 단, 자기 자신 write 는 제외
      COUNTIF(by_sq AND reader_dst_norm != tbl_norm)              AS sq_read_jobs
    FROM reads
    GROUP BY tbl_norm
  )"""


def scheduled_queries(
    since_days: int = 30,
    only_orphans: bool = False,
    limit: int = 200,
    client: Optional[bigquery.Client] = None,
) -> dict[str, Any]:
    """예약쿼리(논리 destination 단위) 목록 + 사용/정리 판정.

    Args:
        since_days: 분석 윈도우(일). run 통계·조회 통계 모두 이 기간 기준.
        only_orphans: True 면 orphan(미조회) 만 반환 — 정리 대상만 보기.
        limit: 최대 반환 수 (1..500).

    Returns:
        {"since_days": N, "total": M, "summary": {orphan, low_use, active},
         "scheduled_queries": [
            {destination, display_name, asset_id, statement_types, run_count,
             last_run_at, total_bytes, total_gb, schedule_hint,
             non_sq_read_jobs, non_sq_readers, last_read_at, pipeline_read_jobs,
             verdict}, ...]}  — orphan 우선, 그다음 비용(스캔량) 내림차순.
    """
    if client is None:
        client = get_client()
    since_days = max(1, int(since_days))
    limit = max(1, min(int(limit), 500))

    audit = catalog_table("catalog_audit_jobs")
    dst_norm = _norm_sql(
        "destination_table.project_id",
        "destination_table.dataset_id",
        "destination_table.table_id",
    )
    sql = f"""
  WITH sq AS (
    SELECT
      {dst_norm}                                   AS dst_norm,
      statement_type,
      total_bytes_processed,
      creation_time,
      query_hash,
      query_excerpt
    FROM {audit}
    WHERE DATE(creation_time, 'Asia/Seoul') >=
          DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL @days DAY)
      AND STARTS_WITH(job_id, '{_SQ_PREFIX}')
      AND destination_table.table_id IS NOT NULL
  ),
  sq_agg AS (
    SELECT
      dst_norm,
      COUNT(*)                                          AS run_count,
      MAX(creation_time)                                AS last_run_at,
      SUM(IFNULL(total_bytes_processed, 0))             AS total_bytes,
      ARRAY_AGG(DISTINCT statement_type IGNORE NULLS)   AS statement_types,
      COUNT(DISTINCT query_hash)                        AS distinct_sql,
      -- 대표 쿼리 본문(가장 최근 run 의 excerpt 첫 280자)
      SUBSTR(ARRAY_AGG(query_excerpt ORDER BY creation_time DESC LIMIT 1)[OFFSET(0)], 1, 280)
                                                        AS query_preview
    FROM sq
    GROUP BY dst_norm
  ),
  {_reads_cte(audit)}
  SELECT
    s.dst_norm                                          AS destination,
    s.run_count,
    s.last_run_at,
    s.total_bytes,
    ROUND(s.total_bytes / POW(1024, 3), 2)              AS total_gb,
    s.statement_types,
    s.distinct_sql,
    s.query_preview,
    IFNULL(ra.non_sq_read_jobs, 0)                      AS non_sq_read_jobs,
    IFNULL(ra.non_sq_readers, 0)                        AS non_sq_readers,
    ra.last_non_sq_read                                 AS last_read_at,
    IFNULL(ra.sq_read_jobs, 0)                          AS pipeline_read_jobs
  FROM sq_agg s
  LEFT JOIN read_agg ra ON ra.tbl_norm = s.dst_norm
  ORDER BY IFNULL(ra.non_sq_read_jobs, 0) ASC, s.total_bytes DESC
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("days", "INT64", since_days)]
    )
    rows = [_serialize(dict(r)) for r in client.query(sql, job_config=job_config).result()]

    # DTS 메타(이름/URL/스케줄/disabled) 보강 — 실패 시 빈 맵 → 합성 이름 폴백.
    dts_map = scheduled_query_map()

    summary = {"orphan": 0, "pipeline_only": 0, "low_use": 0, "active": 0}
    out: list[dict[str, Any]] = []
    for r in rows:
        verdict = _verdict(
            int(r["non_sq_readers"]), int(r["non_sq_read_jobs"]), int(r["pipeline_read_jobs"])
        )
        summary[verdict] += 1
        if only_orphans and verdict != "orphan":
            continue
        dst = r["destination"]
        meta = dts_map.get(dst)
        out.append({
            "destination": dst,
            "asset_id": f"scheduled_query:{dst}",
            "display_name": (meta or {}).get("display_name") or f"→ {dst.split('.', 1)[-1]}",
            "url": (meta or {}).get("url"),
            "disabled": (meta or {}).get("disabled"),
            "verdict": verdict,
            "run_count": r["run_count"],
            "schedule": (meta or {}).get("schedule"),
            "schedule_hint": _schedule_hint(int(r["run_count"]), since_days),
            "last_run_at": r["last_run_at"],
            "total_gb": r["total_gb"],
            "statement_types": r["statement_types"],
            "distinct_sql": r["distinct_sql"],
            "non_sq_read_jobs": r["non_sq_read_jobs"],
            "non_sq_readers": r["non_sq_readers"],
            "last_read_at": r["last_read_at"],
            "pipeline_read_jobs": r["pipeline_read_jobs"],
            "query_preview": r["query_preview"],
        })

    out = out[:limit]
    return {
        "since_days": since_days,
        "total": len(out),
        "summary": summary,
        "scheduled_queries": out,
    }


def scheduled_query_count(
    since_days: int = 30,
    client: Optional[bigquery.Client] = None,
) -> int:
    """예약쿼리(논리 destination 단위) 개수만 경량 조회.

    overview 첫 호출을 가볍게 유지하기 위해 reads CTE / DTS 보강 없이
    destination 정규화 distinct 개수만 센다. 실패 시 0 (overview 가 깨지지 않게).
    """
    if client is None:
        client = get_client()
    since_days = max(1, int(since_days))
    audit = catalog_table("catalog_audit_jobs")
    dst_norm = _norm_sql(
        "destination_table.project_id",
        "destination_table.dataset_id",
        "destination_table.table_id",
    )
    sql = f"""
    SELECT COUNT(DISTINCT {dst_norm}) AS c
    FROM {audit}
    WHERE DATE(creation_time, 'Asia/Seoul') >=
          DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL @days DAY)
      AND STARTS_WITH(job_id, '{_SQ_PREFIX}')
      AND destination_table.table_id IS NOT NULL
    """
    jc = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("days", "INT64", since_days)]
    )
    rows = list(client.query(sql, job_config=jc).result())
    return int(rows[0]["c"]) if rows else 0


def _schedule_hint(run_count: int, since_days: int) -> str:
    """run 빈도로 스케줄 주기를 근사(audit 만으로는 정확한 cron 불가)."""
    per_day = run_count / max(1, since_days)
    if per_day >= 20:
        return "hourly+"
    if per_day >= 0.8:
        return "daily"
    if per_day >= 0.2:
        return "weekly"
    return "irregular"


def _base_table(name: str) -> str:
    """비교용 테이블 base: 마지막 세그먼트에서 `_*`·date 샤드 suffix 제거 후 소문자."""
    import re
    seg = (name or "").strip().strip("`").split(".")[-1]
    seg = re.sub(r"_\*$", "", seg)
    seg = re.sub(_NORM_RE, "", seg)
    return seg.lower()


def resolve_destination(
    raw: str,
    since_days: int = 30,
    client: Optional[bigquery.Client] = None,
) -> tuple[Optional[str], list[str]]:
    """사용자가 넘긴 부분 이름을 정규화 destination 키로 해석.

    "dashboard_svc_daily_np_only_summary" 같은 테이블명만 줘도
    "prod-project.dashboard.dashboard_svc_daily_np_only_summary_*" 로 매칭한다.

    Returns:
        (resolved_key, candidates). 유일 매칭이면 (key, []), 모호하면 (None, [후보…]),
        매칭 없으면 (None, []).
    """
    if client is None:
        client = get_client()
    raw_clean = (raw or "").strip().strip("`")

    audit = catalog_table("catalog_audit_jobs")
    dst_norm = _norm_sql(
        "destination_table.project_id",
        "destination_table.dataset_id",
        "destination_table.table_id",
    )
    sql = f"""
    SELECT DISTINCT {dst_norm} AS d
    FROM {audit}
    WHERE DATE(creation_time, 'Asia/Seoul') >=
          DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL @days DAY)
      AND STARTS_WITH(job_id, '{_SQ_PREFIX}')
      AND destination_table.table_id IS NOT NULL
    """
    jc = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("days", "INT64", max(1, int(since_days)))]
    )
    cands = [r["d"] for r in client.query(sql, job_config=jc).result()]

    low = raw_clean.lower()
    # 1) 전체 경로 정확/부분 일치 (project.dataset.table 형태로 줬을 때)
    full = [c for c in cands if c.lower() == low or c.lower().rstrip("_*") == low.rstrip("_*")]
    if not full:
        full = [c for c in cands if c.lower().endswith("." + low) or c.lower().endswith("." + low + "_*")]
    if len(full) == 1:
        return full[0], []
    if len(full) > 1:
        return None, full

    # 2) 테이블 base 이름 일치 (테이블명만 줬을 때)
    rb = _base_table(raw_clean)
    exact = [c for c in cands if _base_table(c) == rb]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, exact

    # 3) 부분 포함
    part = [c for c in cands if rb and rb in _base_table(c)]
    if len(part) == 1:
        return part[0], []
    return None, part


def scheduled_query_detail(
    destination: str,
    since_days: int = 30,
    consumer_limit: int = 20,
    client: Optional[bigquery.Client] = None,
) -> dict[str, Any]:
    """단일 예약쿼리 상세 — 소스(lineage in) + 소비자 목록 + 콘솔 URL.

    destination 은 부분 이름도 허용한다("dashboard_svc_daily_np_only_summary" 처럼
    테이블명만 줘도 자동으로 정규화 키로 해석). 모호하면 후보 목록을 돌려준다.

    Args:
        destination: 테이블명 또는 `dataset.table` 또는 `project.dataset.table[_*]`.
        since_days: 분석 윈도우(일).
        consumer_limit: 소비자(조회 사용자) 최대 반환 수.
    """
    if client is None:
        client = get_client()
    since_days = max(1, int(since_days))
    consumer_limit = max(1, min(int(consumer_limit), 100))

    # 부분 이름 → 정규화 키 해석. 매칭 못 하면 후보를 안내(URL/상세를 위해 필수).
    resolved, candidates = resolve_destination(destination, since_days=since_days, client=client)
    if not resolved:
        return {
            "query": destination,
            "resolved": False,
            "message": (
                "정확한 예약쿼리 destination 을 특정하지 못했습니다. "
                "아래 후보 중 하나의 destination 값으로 다시 호출하세요."
                if candidates else
                "해당 이름의 예약쿼리 destination 을 최근 기간에서 찾지 못했습니다."
            ),
            "candidates": candidates,
        }
    destination = resolved

    audit = catalog_table("catalog_audit_jobs")
    dst_norm = _norm_sql(
        "destination_table.project_id",
        "destination_table.dataset_id",
        "destination_table.table_id",
    )
    ref_norm = _norm_sql("r.project_id", "r.dataset_id", "r.table_id")
    tbl_norm = _norm_sql("r2.project_id", "r2.dataset_id", "r2.table_id")

    # 1) SQ 자신의 run: 소스 테이블(referenced) + 대표 쿼리.
    sources_sql = f"""
    SELECT
      ARRAY_AGG(DISTINCT {ref_norm} IGNORE NULLS) AS source_tables,
      COUNT(DISTINCT job_id) AS run_count,  -- UNNEST(referenced_tables) 로 곱해지므로 DISTINCT
      MAX(creation_time) AS last_run_at,
      SUBSTR(ARRAY_AGG(query_excerpt ORDER BY creation_time DESC LIMIT 1)[OFFSET(0)], 1, 8192) AS query_excerpt
    FROM {audit}, UNNEST(referenced_tables) AS r
    WHERE DATE(creation_time, 'Asia/Seoul') >=
          DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL @days DAY)
      AND STARTS_WITH(job_id, '{_SQ_PREFIX}')
      AND {dst_norm} = @dst
    """
    # 2) destination 소비자: 비-SQ 잡 + 다른 SQ 분리.
    consumers_sql = f"""
    SELECT
      user_email,
      STARTS_WITH(job_id, '{_SQ_PREFIX}') AS is_pipeline,
      COUNT(*) AS read_jobs,
      MAX(creation_time) AS last_read_at,
      SUM(IFNULL(total_bytes_processed, 0)) AS total_bytes
    FROM {audit}, UNNEST(referenced_tables) AS r2
    WHERE DATE(creation_time, 'Asia/Seoul') >=
          DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL @days DAY)
      AND {tbl_norm} = @dst
      AND NOT (STARTS_WITH(job_id, '{_SQ_PREFIX}')
               AND {_norm_sql('destination_table.project_id','destination_table.dataset_id','destination_table.table_id')} = @dst)
    GROUP BY user_email, is_pipeline
    ORDER BY read_jobs DESC
    LIMIT @lim
    """
    params = [
        bigquery.ScalarQueryParameter("dst", "STRING", destination),
        bigquery.ScalarQueryParameter("days", "INT64", since_days),
        bigquery.ScalarQueryParameter("lim", "INT64", consumer_limit),
    ]
    jc = bigquery.QueryJobConfig(query_parameters=params)

    src_rows = [_serialize(dict(r)) for r in client.query(sources_sql, job_config=jc).result()]
    src = src_rows[0] if src_rows else {}
    consumers = [_serialize(dict(r)) for r in client.query(consumers_sql, job_config=jc).result()]

    non_sq = [c for c in consumers if not c["is_pipeline"]]
    pipeline_jobs = sum(int(c["read_jobs"]) for c in consumers if c["is_pipeline"])
    verdict = _verdict(
        len({c["user_email"] for c in non_sq}),
        sum(int(c["read_jobs"]) for c in non_sq),
        pipeline_jobs,
    )
    meta = scheduled_query_map().get(destination) or {}
    return {
        "resolved": True,
        "display_name": meta.get("display_name") or f"→ {destination.split('.', 1)[-1]}",
        # URL 을 전면에 — 답변에 반드시 콘솔 링크로 안내할 것.
        "url": meta.get("url"),
        "console_link": meta.get("url"),
        "destination": destination,
        "asset_id": f"scheduled_query:{destination}",
        "schedule": meta.get("schedule"),
        "disabled": meta.get("disabled"),
        "verdict": verdict,
        "since_days": since_days,
        "run_count": src.get("run_count"),
        "last_run_at": src.get("last_run_at"),
        "source_tables": src.get("source_tables") or [],
        "query_excerpt": src.get("query_excerpt"),
        "consumers": consumers,
    }
