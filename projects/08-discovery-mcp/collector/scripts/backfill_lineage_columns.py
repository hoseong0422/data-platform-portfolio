"""90일 catalog_lineage_columns backfill.

기존 row 를 TRUNCATE 한 뒤 catalog_audit_jobs 의 최근 90일치 mutation
audit row 를 sqlglot 으로 파싱해서 catalog_lineage_columns 에 INSERT.

sqlglot 의 SIGALRM 가드 (Q-U, parsers/sqlglot_lineage.py 의 SINGLE_CALL_TIMEOUT_SEC)
가 적용된 상태라 hang query 도 30초 cap.

실행 (대략 8~10 시간 wall-time):
  uv run python scripts/backfill_lineage_columns.py
또는 background:
  nohup uv run python scripts/backfill_lineage_columns.py > /tmp/backfill_lineage.log 2>&1 &
"""
from __future__ import annotations

import logging
import os
import sys
import time
from datetime import datetime, timezone

from google.cloud import bigquery

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from parsers.sqlglot_lineage import build_rows, stats_summary  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("backfill")

CATALOG_PROJECT = "analytics-project"
CATALOG_DATASET = "data_catalog"
LOCATION = "us"
AUDIT_TABLE = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_audit_jobs"
COLUMNS_TABLE = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_columns"
LINEAGE_COLUMNS_TABLE = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_lineage_columns"
DAYS = 90
INSERT_CHUNK = 500
PROGRESS_EVERY = 200


def main() -> None:
    overall_start = time.time()
    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)

    # 0) TRUNCATE 기존 row
    log.info("Step 0: TRUNCATE %s", LINEAGE_COLUMNS_TABLE)
    client.query(f"TRUNCATE TABLE `{LINEAGE_COLUMNS_TABLE}`").result()
    log.info("  TRUNCATE 완료")

    # 1) audit 90일치 로드
    t0 = time.time()
    log.info("Step 1: %d일치 audit row 로드", DAYS)
    audit_q = f"""
    SELECT
      job_id, query_excerpt,
      project_id,
      STRUCT(
        destination_table.project_id AS project_id,
        destination_table.dataset_id AS dataset_id,
        destination_table.table_id   AS table_id
      ) AS destination_table
    FROM `{AUDIT_TABLE}`
    WHERE DATE(creation_time, 'Asia/Seoul')
          BETWEEN DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL {DAYS} DAY)
              AND DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL 1 DAY)
      AND destination_table.table_id IS NOT NULL
      AND statement_type IN (
        'CREATE_TABLE_AS_SELECT','MERGE','INSERT','UPDATE',
        'CREATE_TABLE','CREATE_VIEW','CREATE_MATERIALIZED_VIEW',
        'CREATE_OR_REPLACE_TABLE','CREATE_OR_REPLACE_VIEW',
        'SCHEDULED_QUERY'
      )
      AND query_excerpt IS NOT NULL
    """
    audit_rows = []
    for r in client.query(audit_q).result():
        audit_rows.append({
            "job_id": r["job_id"],
            "query_excerpt": r["query_excerpt"],
            # 2-part 참조 보정 기준 프로젝트 (수집 source 가 2개 이상이라 필수)
            "project_id": r["project_id"],
            "destination_table": dict(r["destination_table"]) if r["destination_table"] else {},
        })
    log.info("  audit_rows=%d (elapsed=%.1fs)", len(audit_rows), time.time() - t0)

    # 2) catalog_columns 로드
    t0 = time.time()
    log.info("Step 2: catalog_columns 로드")
    cols_q = f"SELECT asset_id, column_name FROM `{COLUMNS_TABLE}`"
    columns_by_asset: dict[str, list[str]] = {}
    for r in client.query(cols_q).result():
        columns_by_asset.setdefault(r["asset_id"], []).append(r["column_name"])
    log.info(
        "  assets=%d, columns_total=%d (elapsed=%.1fs)",
        len(columns_by_asset),
        sum(len(v) for v in columns_by_asset.values()),
        time.time() - t0,
    )

    # 3) sqlglot 파싱 — 가장 오래 걸리는 단계
    t0 = time.time()
    log.info("Step 3: sqlglot 파싱 시작 (예상 8~10 시간, %d건마다 진행 로그)", PROGRESS_EVERY)
    lineage_rows, stats = build_rows(
        audit_rows=audit_rows,
        columns_by_asset=columns_by_asset,
        progress_every=PROGRESS_EVERY,
    )
    log.info(
        "  파싱 완료: %s (elapsed=%.1fs / %.2fh)",
        stats_summary(stats),
        time.time() - t0,
        (time.time() - t0) / 3600,
    )

    if not lineage_rows:
        log.warning("No column lineage rows produced — abort INSERT.")
        return

    # 4) INSERT (chunked streaming insert; chunk=500)
    t0 = time.time()
    log.info("Step 4: INSERT %d rows (chunk=%d)", len(lineage_rows), INSERT_CHUNK)
    table = client.get_table(LINEAGE_COLUMNS_TABLE)
    now_iso = datetime.now(tz=timezone.utc).isoformat()
    payload = [
        {
            "src_asset_id":    r.src_asset_id,
            "src_column":      r.src_column,
            "dst_asset_id":    r.dst_asset_id,
            "dst_column":      r.dst_column,
            "confidence":      r.confidence,
            "parser":          r.parser,
            "evidence_job_id": r.evidence_job_id,
            "observed_at":     now_iso,
        }
        for r in lineage_rows
    ]
    inserted = 0
    for i in range(0, len(payload), INSERT_CHUNK):
        chunk = payload[i:i + INSERT_CHUNK]
        errors = client.insert_rows_json(table, chunk)
        if errors:
            raise RuntimeError(f"BQ insert errors at chunk {i}: {errors[:3]}")
        inserted += len(chunk)
        if (i // INSERT_CHUNK) % 20 == 0:
            log.info("  inserted %d/%d", inserted, len(payload))
    log.info("  INSERT 완료: %d rows (elapsed=%.1fs)", inserted, time.time() - t0)

    total_sec = time.time() - overall_start
    log.info(
        "[DONE] total elapsed=%.1fs (%.2fh)  jobs_ok=%d timeout=%d parse_fail=%d rows=%d",
        total_sec, total_sec / 3600,
        stats.jobs_ok, stats.jobs_timeout, stats.jobs_parse_fail,
        len(lineage_rows),
    )


if __name__ == "__main__":
    main()
