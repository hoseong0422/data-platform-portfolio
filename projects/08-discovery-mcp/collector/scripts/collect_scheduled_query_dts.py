"""예약쿼리(BigQuery Data Transfer Service) config 수집 → BQ staging 적재.

audit 로그(catalog_audit_jobs)에는 예약쿼리의 사람용 이름·config_id·스케줄이 없다.
그 정보는 DTS(Data Transfer Service)에만 있으므로 `list_transfer_configs` 로 가져와
**정규화 destination** 단위 staging row 로 만든다. transform(scheduled_query_assets.sql)
이 이 staging 을 catalog_audit_jobs 와 destination 으로 조인해 catalog_scheduled_queries
/ catalog_assets / catalog_lineage 를 만든다.

설계 핵심:
  - 예약쿼리는 **prod-project(회사 데이터 BQ)/us** 에 있다 — 카탈로그 프로젝트(analytics-project)가 아니다.
  - destination 정규화는 audit 쪽(`_YYYYMMDD`/`_YYYYMM`→`_*`)과 **반드시 동일 레벨**이라야
    transform 조인이 맞는다. 템플릿 토큰(`{run_time|...}`)도 `_*` 로 동치.
  - 템플릿형 config 는 `destination_table_name_template` 1개 → destination 1개.
  - DML형 config(template 비어있음)는 쿼리 본문의 INSERT/MERGE/CREATE 대상을 **모두** 추출해
    destination 여러 개(첫 매치가 중간 temp 라 빗나가는 것 방지). → config 당 staging row N개.
  - **BQ/DTS 인증은 ADC** — 로컬 `gcloud auth application-default login`, in-cluster Workload Identity.
    권한: `bigquery.transfers.get`(list) on prod-project + dataEditor on analytics-project.data_catalog.

실행 예:
  python collect_scheduled_query_dts.py --dry-run         # DTS 조회·정규화만, 적재 없음
  python collect_scheduled_query_dts.py                   # analytics-project staging 적재 (오늘자 DELETE+INSERT)
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import re
from typing import Any
from zoneinfo import ZoneInfo

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("collect_scheduled_query_dts")

# ──────────────────────────────────────────────────────────────────────────────
# 상수
# ──────────────────────────────────────────────────────────────────────────────
CATALOG_PROJECT = os.environ.get("CATALOG_PROJECT", "analytics-project")
CATALOG_DATASET = os.environ.get("CATALOG_DATASET", "data_catalog")
LOCATION        = os.environ.get("CATALOG_LOCATION", "US")

STAGING_TABLE = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_staging_scheduled_queries"

# 예약쿼리가 사는 곳 (회사 데이터 BQ). 카탈로그(analytics-project)와 다름.
SQ_PROJECT     = os.environ.get("DISCOVERY_SQ_PROJECT", "prod-project")
SQ_LOCATION    = os.environ.get("DISCOVERY_SQ_LOCATION", "us")
_SQ_DATA_SOURCE = "scheduled_query"

KST = ZoneInfo("Asia/Seoul")

# 템플릿 date 토큰(`_{run_time-24h|"%Y%m%d"}` 등) → `_*`. audit 의 `_YYYYMMDD→_*` 와 동일 키.
_TEMPLATE_TOKEN_RE = re.compile(r"_?\{[^}]*\}")
# date 샤드 suffix(`_YYYYMMDD`/`_YYYYMM`) → `_*`. audit/MCP 의 _NORM_RE 와 동일.
_SHARD_RE = re.compile(r"_[0-9]{6,8}$")
# DML형 예약쿼리(template 없음)의 대상 테이블 추출: INSERT INTO / MERGE [INTO] /
# CREATE [OR REPLACE] TABLE [IF NOT EXISTS] 뒤 backtick 테이블명.
_DML_TARGET_RE = re.compile(
    r"(?:INSERT\s+INTO|MERGE(?:\s+INTO)?|CREATE\s+(?:OR\s+REPLACE\s+)?TABLE(?:\s+IF\s+NOT\s+EXISTS)?)"
    r"\s+`([^`]+)`",
    re.IGNORECASE,
)


# ──────────────────────────────────────────────────────────────────────────────
# destination 정규화
# ──────────────────────────────────────────────────────────────────────────────
def _norm_template(dataset: str, template: str) -> str:
    """`{project}.{dataset}.{정규화 테이블}` 키 — audit destination 정규화와 일치."""
    table = _TEMPLATE_TOKEN_RE.sub("_*", template or "")
    table = _SHARD_RE.sub("_*", table)
    return f"{SQ_PROJECT}.{dataset}.{table}"


def _dml_target_keys(query: str, dataset: str) -> list[str]:
    """DML형 SQ(template 없음)의 대상 테이블을 쿼리에서 모두 추출해 정규화 키로.

    한 예약쿼리가 temp + 최종 테이블 여러 개에 쓸 수 있으므로 매치를 전부 등록한다.
    1~3 파트 허용: 3파트 그대로, 2파트는 SQ_PROJECT 접두, 1파트는 config dataset 보강.
    """
    keys: list[str] = []
    for m in _DML_TARGET_RE.finditer(query or ""):
        parts = m.group(1).split(".")
        if len(parts) == 3:
            proj, ds, tbl = parts
        elif len(parts) == 2:
            proj, ds, tbl = SQ_PROJECT, parts[0], parts[1]
        elif len(parts) == 1 and dataset:
            proj, ds, tbl = SQ_PROJECT, dataset, parts[0]
        else:
            continue
        keys.append(f"{proj}.{ds}.{_SHARD_RE.sub('_*', tbl)}")
    # config 내 중복 destination 제거(순서 보존)
    seen: set[str] = set()
    out: list[str] = []
    for k in keys:
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _console_url(config_id: str) -> str:
    return (
        "https://console.cloud.google.com/bigquery/scheduled-queries/"
        f"locations/{SQ_LOCATION}/configs/{config_id}/runs?project={SQ_PROJECT}"
    )


# ──────────────────────────────────────────────────────────────────────────────
# 수집
# ──────────────────────────────────────────────────────────────────────────────
def build_rows(project: str = SQ_PROJECT, location: str = SQ_LOCATION) -> list[dict[str, Any]]:
    """DTS 예약쿼리 config → staging row 목록 (destination 당 1 row).

    실패 시 예외를 올린다 (DAG 가 retry/실패 처리). 단, 매핑 키를 못 만든 config 는
    스킵하고 경고만 남긴다(예약쿼리 분석은 audit 만으로도 동작 — staging 은 이름/URL 보강용).
    """
    from google.cloud import bigquery_datatransfer

    client = bigquery_datatransfer.DataTransferServiceClient()
    parent = f"projects/{project}/locations/{location}"

    rows: list[dict[str, Any]] = []
    n_configs = n_skipped = 0
    for cfg in client.list_transfer_configs(parent=parent):
        if cfg.data_source_id != _SQ_DATA_SOURCE:
            continue
        n_configs += 1
        config_id = cfg.name.rsplit("/", 1)[-1]
        params = dict(cfg.params) if cfg.params else {}
        template = params.get("destination_table_name_template", "")
        dataset = cfg.destination_dataset_id or ""
        if template and dataset:
            keys = [_norm_template(dataset, template)]
        else:
            keys = _dml_target_keys(params.get("query", ""), dataset)
        if not keys:
            n_skipped += 1
            log.warning("매핑 키 없음 — config 스킵: %s (%s)", config_id, cfg.display_name)
            continue
        base = {
            "config_id": config_id,
            "display_name": cfg.display_name or None,
            "url": _console_url(config_id),
            "schedule": cfg.schedule or None,
            "disabled": bool(getattr(cfg, "disabled", False)),
            "dataset": dataset or None,
            "table_template": template or None,
            "data_source_id": cfg.data_source_id,
        }
        for key in keys:
            rows.append({**base, "destination": key})

    log.info("DTS configs=%d, staging rows=%d, skipped(no key)=%d", n_configs, len(rows), n_skipped)
    return rows


def load_to_staging(snapshot_date: dt.date, rows: list[dict[str, Any]]) -> int:
    """오늘자 staging 적재 (DELETE → INSERT, idempotent). 적재 행수 반환."""
    from google.cloud import bigquery

    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)
    client.query(
        f"DELETE FROM `{STAGING_TABLE}` WHERE snapshot_date = DATE('{snapshot_date.isoformat()}')"
    ).result()
    if not rows:
        log.warning("staging row 0 — INSERT 생략")
        return 0
    payload = [{**r, "snapshot_date": snapshot_date.isoformat()} for r in rows]
    table = client.get_table(STAGING_TABLE)
    errors = client.insert_rows_json(table, payload)
    if errors:
        raise RuntimeError(f"BQ insert errors: {errors[:5]}")
    log.info("Inserted %d rows into %s (snapshot=%s)", len(payload), STAGING_TABLE, snapshot_date)
    return len(payload)


def main() -> None:
    ap = argparse.ArgumentParser(description="예약쿼리 DTS config → BQ staging 수집")
    ap.add_argument("--dry-run", action="store_true", help="DTS 조회·정규화만, BQ 적재 안 함")
    ap.add_argument("--project", default=SQ_PROJECT, help=f"예약쿼리 프로젝트 (기본 {SQ_PROJECT})")
    ap.add_argument("--location", default=SQ_LOCATION, help=f"예약쿼리 location (기본 {SQ_LOCATION})")
    args = ap.parse_args()

    rows = build_rows(project=args.project, location=args.location)
    if args.dry_run:
        for r in rows[:20]:
            log.info("  %s  ←  %s [%s]", r["destination"], r["display_name"], r["config_id"])
        log.info("dry-run: %d staging rows (적재 안 함)", len(rows))
        return
    snapshot = dt.datetime.now(tz=KST).date()
    load_to_staging(snapshot, rows)


if __name__ == "__main__":
    main()
