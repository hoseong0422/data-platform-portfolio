"""SELECT * 컬럼 추적 실패 원인 진단 + default project 보정 효과 측정 (Q-W, Q-X).

90일 audit 의 SELECT * mutation query 샘플을 sqlglot 으로 돌려서 컬럼 단위
추적 실패가 "왜" 일어나는지 분류하고, default project 보정(Q-X) ON/OFF 를
같은 샘플로 비교한다 (catalog_columns 는 1회만 로드).

버킷:
  tracked            : sqlglot 이 leaf(src BQ 컬럼) 를 잡음
  namematch          : leaf 실패지만 Q-W 이름 매칭으로 src 유일 추정 가능
  no_refs            : query 에 FQ BQ 테이블 참조가 없음 (2-part 참조 / CTE-only)
  src_not_in_catalog : refs 는 있으나 catalog_columns 에 스키마 없음
  ambiguous          : dst_column 이름을 가진 src 가 2개+ (모호)
  name_absent        : refs 카탈로그에 있으나 dst_column 이름의 src 컬럼이 0개

실행:
  DRY_RUN=1 uv run python scripts/diagnose_select_star.py
  SAMPLE=500 uv run python scripts/diagnose_select_star.py
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from collections import Counter

from google.cloud import bigquery

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import sqlglot  # noqa: E402
from sqlglot.lineage import lineage as sqlglot_lineage  # noqa: E402

from parsers.sqlglot_lineage import (  # noqa: E402
    SINGLE_CALL_TIMEOUT_SEC,
    _build_minimal_schema,
    _can_use_alarm,
    _extract_referenced_tables,
    _match_src_by_name,
    _qualify_default_project,
    _sqlglot_alarm_handler,
    _walk_leaves,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("diag")

CATALOG_PROJECT = "analytics-project"
CATALOG_DATASET = "data_catalog"
LOCATION = "us"
AUDIT_TABLE = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_audit_jobs"
COLUMNS_TABLE = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_columns"
DAYS = 90
SAMPLE = int(os.environ.get("SAMPLE", "500"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"
BUCKET_ORDER = ("tracked", "namematch", "src_not_in_catalog", "no_refs", "ambiguous", "name_absent")

AUDIT_Q = f"""
SELECT job_id, query_excerpt,
  project_id AS job_project,
  destination_table.project_id AS p,
  destination_table.dataset_id AS d,
  destination_table.table_id   AS t
FROM `{AUDIT_TABLE}`
WHERE DATE(creation_time, 'Asia/Seoul')
      BETWEEN DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL {DAYS} DAY)
          AND DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL 1 DAY)
  AND destination_table.table_id IS NOT NULL
  AND statement_type IN (
    'CREATE_TABLE_AS_SELECT','MERGE','INSERT','UPDATE',
    'CREATE_TABLE','CREATE_VIEW','CREATE_MATERIALIZED_VIEW',
    'CREATE_OR_REPLACE_TABLE','CREATE_OR_REPLACE_VIEW','SCHEDULED_QUERY'
  )
  AND query_excerpt IS NOT NULL
  AND REGEXP_CONTAINS(query_excerpt, r'(?i)\\bSELECT\\s+\\*')
ORDER BY RAND()
LIMIT {SAMPLE}
"""
COLS_Q = f"SELECT asset_id, column_name FROM `{COLUMNS_TABLE}`"


def _dry_run(client: bigquery.Client) -> None:
    for name, q in (("audit sample", AUDIT_Q), ("columns", COLS_Q)):
        cfg = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
        job = client.query(q, job_config=cfg)
        log.info("[dry-run] %-13s scan=%.2f GB", name, job.total_bytes_processed / 1e9)


def _classify(parsed, dst_asset, dst_columns, cols, buckets, use_alarm, samples=None):
    refs = _extract_referenced_tables(parsed)
    ref_ids = [f"{c}.{d}.{t}" for (c, d, t) in refs]
    refs_in_catalog = [a for a in ref_ids if cols.get(a)]
    schema = _build_minimal_schema(refs, cols)
    for col in dst_columns:
        node = None
        if use_alarm:
            signal.alarm(SINGLE_CALL_TIMEOUT_SEC)
        try:
            node = sqlglot_lineage(col, parsed, schema=schema, dialect="bigquery")
        except Exception:  # noqa: BLE001
            pass
        finally:
            if use_alarm:
                signal.alarm(0)

        leaves = _walk_leaves(node) if node is not None else []
        if leaves:
            buckets["tracked"] += 1
            if samples is not None and len(samples) < 12:
                samples.append(f"{leaves[0][0]}.{leaves[0][1]} -> {dst_asset}.{col}")
            continue
        if not ref_ids:
            buckets["no_refs"] += 1
            continue
        if not refs_in_catalog:
            buckets["src_not_in_catalog"] += 1
            continue
        if _match_src_by_name(col, ref_ids, dst_asset, cols) is not None:
            buckets["namematch"] += 1
            continue
        cand = sum(
            1 for a in refs_in_catalog
            if a != dst_asset and any(c.lower() == col.lower() for c in cols.get(a, []))
        )
        buckets["ambiguous" if cand > 1 else "name_absent"] += 1


def _report(label, buckets):
    total = sum(buckets.values())
    log.info("[%s] 컬럼 분류 (total=%d):", label, total)
    for k in BUCKET_ORDER:
        n = buckets.get(k, 0)
        log.info("  %-20s %7d  (%.1f%%)", k, n, 100.0 * n / total if total else 0)
    return total


def main() -> None:
    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)
    if DRY_RUN:
        _dry_run(client)
        return

    t0 = time.time()
    audit = [dict(r) for r in client.query(AUDIT_Q).result()]
    log.info("audit sample=%d (%.1fs)", len(audit), time.time() - t0)

    t0 = time.time()
    cols: dict[str, list[str]] = {}
    for r in client.query(COLS_Q).result():
        cols.setdefault(r["asset_id"], []).append(r["column_name"])
    log.info("catalog assets=%d (%.1fs)", len(cols), time.time() - t0)

    use_alarm = _can_use_alarm()
    if use_alarm:
        signal.signal(signal.SIGALRM, _sqlglot_alarm_handler)

    off: Counter[str] = Counter()
    on: Counter[str] = Counter()
    job_outcome: Counter[str] = Counter()
    on_samples: list[str] = []
    patched_total = 0

    for row in audit:
        sql = (row.get("query_excerpt") or "").strip()
        dst_asset = f"{row['p']}.{row['d']}.{row['t']}"
        dst_columns = cols.get(dst_asset, [])
        if not dst_columns:
            job_outcome["no_dst_schema"] += 1
            continue
        try:
            parsed = sqlglot.parse_one(sql, dialect="bigquery")
        except Exception:  # noqa: BLE001
            job_outcome["parse_fail"] += 1
            continue
        job_outcome["ok"] += 1

        # OFF: 보정 전
        _classify(parsed, dst_asset, dst_columns, cols, off, use_alarm)
        # ON: default project 보정 후 (in-place) 동일 parsed 재분류
        patched_total += _qualify_default_project(parsed, row["job_project"] or row["p"])
        _classify(parsed, dst_asset, dst_columns, cols, on, use_alarm, samples=on_samples)

    if use_alarm:
        signal.signal(signal.SIGALRM, signal.SIG_DFL)

    log.info("=" * 60)
    log.info("job 단위: %s | 보정된 Table 참조=%d", dict(job_outcome), patched_total)
    total = _report("보정 OFF", off)
    _report("보정 ON ", on)
    log.info("-" * 60)
    off_tr, on_tr = off.get("tracked", 0), on.get("tracked", 0)
    log.info("tracked: %d (%.1f%%) → %d (%.1f%%)  Δ=+%d (+%.1f%%p)",
             off_tr, 100.0 * off_tr / total if total else 0,
             on_tr, 100.0 * on_tr / total if total else 0,
             on_tr - off_tr, 100.0 * (on_tr - off_tr) / total if total else 0)
    log.info("보정 ON tracked 샘플:")
    for s in on_samples:
        log.info("    %s", s)


if __name__ == "__main__":
    main()
