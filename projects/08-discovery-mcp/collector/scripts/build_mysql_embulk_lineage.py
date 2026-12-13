"""Q-Y 구현 #4 (선택지1): MySQL → BQ 컬럼 lineage 생성.

embulk config 가 정의한 (mysql source → bq target) 엣지마다, 양쪽 컬럼명을 매칭해
`catalog_lineage_columns` 에 컬럼 단위 lineage 를 적재한다 (parser='mysql_embulk').

선택지1 핵심: custom_query 태스크의 source_table 라벨을 그대로 쓰지 않고
parsers/embulk_query_resolver 로 **실제 FROM 테이블**로 환원해 src 자산을 정확히 연결한다.
  예: 'user_infos_backup' (라벨) → 'app_users' (실제) → mysql:legacy_db.app_users

매칭 방식: src(mysql 실테이블) 컬럼 ∩ dst(bq 타겟) 컬럼 = 같은 이름 → 엣지.
  - 대부분 embulk 잡이 SELECT * 풀카피라 이름매칭 신뢰도 높음 → confidence=0.8.
  - 날짜 샤딩 타겟(`{{ ds_nodash }}`)은 그룹(`_*`) asset_id 로 환원해 백필된 그룹 컬럼과
    이름매칭 (sharded_group_columns_backfill.sql 선행 필요 — B2).

인증: ADC (bigquery.Client(project=...)). 로컬은 `gcloud auth application-default login`.

실행:
  # dry-run (적재 없이 커버리지 리포트)
  uv run python scripts/build_mysql_embulk_lineage.py --dry-run
  # 실제 적재 (오늘자 parser='mysql_embulk' 파티션 멱등 재적재)
  uv run python scripts/build_mysql_embulk_lineage.py
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone

from google.cloud import bigquery

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from parsers.embulk_query_resolver import resolve_dst_table, resolve_source_table  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("mysql_embulk_lineage")

CATALOG_PROJECT = os.environ.get("CATALOG_PROJECT", "analytics-project")
CATALOG_DATASET = os.environ.get("CATALOG_DATASET", "data_catalog")
LOCATION        = os.environ.get("CATALOG_LOCATION", "US")

LINEAGE_TABLE   = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_lineage_columns"
EMBULK_TABLE    = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_embulk_configs"
COLUMNS_TABLE   = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_columns"

PARSER          = "mysql_embulk"
CONFIDENCE      = 0.8


def fetch_edges(client: bigquery.Client) -> list[dict]:
    sql = f"""
    SELECT DISTINCT
      source_db_alias, source_table, custom_query,
      target_project, target_dataset, target_table
    FROM `{EMBULK_TABLE}`
    WHERE source_db_alias IS NOT NULL AND source_table IS NOT NULL
      AND target_project IS NOT NULL AND target_dataset IS NOT NULL AND target_table IS NOT NULL
    """
    return [dict(r) for r in client.query(sql).result()]


def fetch_columns_by_asset(client: bigquery.Client, asset_ids: set[str]) -> dict[str, set[str]]:
    """concrete asset_id 들의 컬럼 집합 로드 (mysql src + bq dst)."""
    out: dict[str, set[str]] = {}
    if not asset_ids:
        return out
    sql = f"""
    SELECT asset_id, column_name
    FROM `{COLUMNS_TABLE}`
    WHERE asset_id IN UNNEST(@ids)
    """
    job = client.query(
        sql,
        job_config=bigquery.QueryJobConfig(
            query_parameters=[bigquery.ArrayQueryParameter("ids", "STRING", list(asset_ids))]
        ),
    )
    for r in job.result():
        out.setdefault(r["asset_id"], set()).add(r["column_name"])
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="MySQL→BQ 컬럼 lineage 생성 (mysql_embulk)")
    ap.add_argument("--dry-run", action="store_true", help="적재 없이 커버리지 리포트만")
    args = ap.parse_args(argv)

    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)

    edges = fetch_edges(client)
    log.info("embulk 엣지 %d개", len(edges))

    # 1) src/dst 자산 해소
    sharded = 0
    resolved = []  # (src_asset_id, dst_asset_id, is_cq)
    src_ids: set[str] = set()
    dst_ids: set[str] = set()
    for e in edges:
        real_src = resolve_source_table(e["source_table"], e.get("custom_query"))
        src_id = f"mysql:{e['source_db_alias']}.{real_src}"
        dst_tbl, is_sharded = resolve_dst_table(e["target_table"])
        # 샤딩 타겟이면 dst_tbl 이 'prefix_*' (= bq_sharded_group asset_id 형식).
        # 그룹 컬럼 백필(sharded_group_columns_backfill.sql) 이후 이름매칭 가능 — B2.
        if is_sharded:
            sharded += 1
        dst_id = f"{e['target_project']}.{e['target_dataset']}.{dst_tbl}"
        resolved.append((src_id, dst_id, bool(e.get("custom_query"))))
        src_ids.add(src_id)
        dst_ids.add(dst_id)

    # 2) 컬럼 집합 로드
    cols = fetch_columns_by_asset(client, src_ids | dst_ids)

    # 3) 이름매칭 → lineage rows (dedup)
    seen: set[tuple] = set()
    rows: list[dict] = []
    now_iso = datetime.now(tz=timezone.utc).isoformat()
    edges_with_both = 0
    src_missing = dst_missing = 0
    for src_id, dst_id, _ in resolved:
        scols = cols.get(src_id)
        dcols = cols.get(dst_id)
        if not scols:
            src_missing += 1
            continue
        if not dcols:
            dst_missing += 1
            continue
        edges_with_both += 1
        for c in scols & dcols:
            key = (src_id, c, dst_id, c)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "src_asset_id": src_id,
                    "src_column": c,
                    "dst_asset_id": dst_id,
                    "dst_column": c,
                    "confidence": CONFIDENCE,
                    "parser": PARSER,
                    "evidence_job_id": None,
                    "observed_at": now_iso,
                }
            )

    # 4) 리포트
    log.info("──────── 커버리지 ────────")
    log.info("엣지 총 %d | 해소 %d (그중 샤딩그룹 타겟 %d)", len(edges), len(resolved), sharded)
    log.info("양쪽컬럼 매칭 엣지 %d | src컬럼없음 %d | dst컬럼없음 %d", edges_with_both, src_missing, dst_missing)
    log.info("생성 컬럼 lineage 엣지 %d", len(rows))

    if args.dry_run:
        for r in rows[:5]:
            log.info("  %s.%s → %s.%s", r["src_asset_id"], r["src_column"], r["dst_asset_id"], r["dst_column"])
        log.info("dry-run: 적재 생략")
        return 0

    if not rows:
        log.warning("생성된 lineage 0건 — 적재 생략")
        return 1

    # 멱등: 오늘자 mysql_embulk 파티션 선삭제 후 append
    client.query(
        f"DELETE FROM `{LINEAGE_TABLE}` "
        f"WHERE parser='{PARSER}' AND DATE(observed_at)=CURRENT_DATE()"
    ).result()
    errors = client.insert_rows_json(client.get_table(LINEAGE_TABLE), rows)
    if errors:
        raise RuntimeError(f"BQ insert errors: {errors[:5]}")
    log.info("적재 완료: %s ← %d rows", LINEAGE_TABLE, len(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
