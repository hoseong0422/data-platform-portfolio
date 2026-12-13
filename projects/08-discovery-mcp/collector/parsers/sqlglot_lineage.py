"""
sqlglot 기반 컬럼 단위 Lineage 파서 — Q-N

입력: catalog_audit_jobs row (job_id, query_excerpt, destination_table)
      + catalog_columns 스키마 (asset_id → [column_name])

출력: catalog_lineage_columns 적재용 row dict 리스트

confidence (Q-N, Q-W):
  - parsed (직접 매핑)                  = 1.0
  - SELECT * (sqlglot leaf 매핑)         = 0.7
  - SELECT * (이름 매칭 폴백, Q-W)       = 0.6  (src 유일 추정, sqlglot 직접추적 실패)
  - 추적 실패                            = 0.5  (또는 SELECT* 인데 이름매칭도 모호하면 0.7 NULL)
  - 파싱 실패                            = 컬럼 미적재 (lineage 테이블은 그대로)

이름 매칭 폴백 (Q-W):
  SELECT * 인데 sqlglot 이 leaf 를 못 잡은 경우(NULL src), query 에 등장한
  src 테이블 중 dst_column 과 같은 이름(case-insensitive)의 컬럼을 가진
  테이블이 정확히 1개면 그것을 src 로 추정 (confidence 0.6).
  0개거나 2개 이상이면 모호 → 기존대로 src=NULL, confidence 0.7.

제약 (Q-N):
  - 파싱 타임아웃 5초 초과 → 컬럼 미적재
  - query 1MB 초과 → 컬럼 미적재 (raw는 hash + 첫 8KB만 보관)
"""
from __future__ import annotations

import logging
import re
import signal
import threading
import time
from dataclasses import dataclass, field
from typing import Iterable

import sqlglot
from sqlglot import exp
from sqlglot.lineage import lineage as sqlglot_lineage

logger = logging.getLogger(__name__)

PARSE_TIMEOUT_SEC = 5.0
# 단일 sqlglot.lineage() 호출이 hang 할 때 강제 중단 (SIGALRM 사용).
# PARSE_TIMEOUT_SEC 는 컬럼 사이 polling 가드라서 단일 호출 안에서는 못 끊음 →
# 별도 wall-clock 캡으로 보호. 정상 query 는 ms 단위라 영향 없음.
# Unix + main thread 에서만 동작 (Windows / sub-thread 환경은 가드 비활성화).
SINGLE_CALL_TIMEOUT_SEC = 30
QUERY_MAX_BYTES = 1_000_000  # 1 MB
SELECT_STAR_RE = re.compile(r"\bSELECT\s+\*", re.IGNORECASE)
# Q-W: SELECT * 이름 매칭 폴백 confidence. sqlglot 직접추적(1.0)/SELECT* leaf(0.7) 보다 낮게.
NAME_MATCH_CONFIDENCE = 0.6
NAME_MATCH_PARSER = "sqlglot_namematch"


class _SqlglotCallTimeout(Exception):
    """단일 sqlglot.lineage() 호출이 SINGLE_CALL_TIMEOUT_SEC 초과 시 raise."""


def _sqlglot_alarm_handler(signum, frame):  # noqa: ARG001
    raise _SqlglotCallTimeout()


def _can_use_alarm() -> bool:
    return (
        hasattr(signal, "SIGALRM")
        and threading.current_thread() is threading.main_thread()
    )


@dataclass
class ColumnLineageRow:
    src_asset_id: str | None
    src_column: str | None
    dst_asset_id: str
    dst_column: str
    confidence: float
    parser: str = "sqlglot"
    evidence_job_id: str | None = None


@dataclass
class ParseStats:
    jobs_total: int = 0
    jobs_too_large: int = 0
    jobs_parse_fail: int = 0
    jobs_timeout: int = 0
    jobs_no_dst_schema: int = 0
    jobs_select_star: int = 0
    jobs_ok: int = 0
    rows_emitted: int = 0
    rows_name_matched: int = 0


def _is_select_star(sql: str) -> bool:
    return bool(SELECT_STAR_RE.search(sql))


def _match_src_by_name(
    dst_column: str,
    ref_asset_ids: list[str],
    dst_asset_id: str,
    columns_by_asset: dict[str, list[str]],
) -> tuple[str, str] | None:
    """SELECT * 추적 실패 시 이름 매칭 폴백 (Q-W).

    query 에 등장한 src 후보 테이블 중 dst_column 과 같은 이름
    (case-insensitive) 의 컬럼을 가진 테이블이 정확히 1개면
    (src_asset_id, src_column) 반환. 0개거나 2개 이상이면 모호 → None.
    """
    dst_lower = dst_column.lower()
    matches: list[tuple[str, str]] = []
    for asset_id in ref_asset_ids:
        if asset_id == dst_asset_id:
            continue
        for col in columns_by_asset.get(asset_id, []):
            if col.lower() == dst_lower:
                matches.append((asset_id, col))
                break  # 한 테이블 내 동일 이름은 1개로 취급
    if len(matches) == 1:
        return matches[0]
    return None


def _qualify_default_project(parsed, default_project: str) -> int:
    """catalog(project) 없는 2-part 테이블 참조에 default project 보정 (Q-X).

    BQ query 는 default project 를 생략한 `dataset.table` 2-part 참조를 흔히
    쓴다. sqlglot 은 catalog 가 비면 테이블을 fully-qualified 로 인식 못 해
    refs 추출·SELECT * expand·leaf 추적이 모두 실패한다 (진단상 미추적의 55%).
    그래서 2-part 참조(db 있고 catalog 없음)에 한해 project 를 채운다.
    1-part(name only)는 CTE 또는 동일 dataset 참조라 보정 대상에서 제외.

    default_project 는 **job 이 실행된 프로젝트**(catalog_audit_jobs.project_id)여야 한다.
    수집 source 가 늘어난 뒤로는 전역 상수를 쓸 수 없다 — analytics-project 에서 실행된 job 의
    `dataset.table` 참조를 prod-project 로 채우면 존재하지도 않는 자산으로 귀속돼
    lineage 가 조용히 오염된다. 보정한 Table 수를 반환.
    """
    patched = 0
    for tbl in parsed.find_all(exp.Table):
        if tbl.args.get("db") and not tbl.args.get("catalog"):
            tbl.set("catalog", exp.to_identifier(default_project))
            patched += 1
    return patched


def _extract_referenced_tables(parsed) -> set[tuple[str, str, str]]:
    """parsed AST 에서 fully-qualified BQ 테이블 참조 추출."""
    refs: set[tuple[str, str, str]] = set()
    for tbl in parsed.find_all(exp.Table):
        catalog = (tbl.catalog or "").strip('`"[]')
        db      = (tbl.db      or "").strip('`"[]')
        name    = (tbl.name    or "").strip('`"[]')
        if catalog and db and name:
            refs.add((catalog, db, name))
    return refs


def _build_minimal_schema(
    refs: set[tuple[str, str, str]],
    columns_by_asset: dict[str, list[str]],
) -> dict:
    """SQL 에 등장한 테이블만 담은 sqlglot schema dict.

    sqlglot.lineage 가 호출마다 dict→MappingSchema 변환을 수행하므로
    크기가 크면 비용 폭증 → 쿼리별 minimal schema 로 우회.
    """
    schema: dict[str, dict[str, dict[str, dict[str, str]]]] = {}
    for catalog, db, table in refs:
        asset_id = f"{catalog}.{db}.{table}"
        cols = columns_by_asset.get(asset_id)
        if not cols:
            continue
        schema.setdefault(catalog, {}).setdefault(db, {})[table] = {c: "UNKNOWN" for c in cols}
    return schema


def _walk_leaves(node) -> list[tuple[str, str]]:
    """sqlglot lineage Node 트리에서 leaf (BQ table.column) 추출.

    leaf 조건: downstream이 비어있고 source가 exp.Table.
    반환: [(asset_id, column_name), ...]
    """
    leaves: list[tuple[str, str]] = []

    def recurse(n, depth: int = 0) -> None:
        if depth > 12:
            return
        downstream = getattr(n, "downstream", None) or []
        if not downstream:
            src = getattr(n, "source", None)
            if isinstance(src, exp.Table):
                catalog = (src.catalog or "").strip('"`[]')
                db = (src.db or "").strip('"`[]')
                tbl = (src.name or "").strip('"`[]')
                if catalog and db and tbl:
                    asset_id = f"{catalog}.{db}.{tbl}"
                    col_name = getattr(n, "name", "") or ""
                    # 'table.col' 형태로 들어올 수 있어 마지막 segment만 취함
                    col_simple = col_name.rsplit(".", 1)[-1]
                    leaves.append((asset_id, col_simple))
            return
        for d in downstream:
            recurse(d, depth + 1)

    try:
        recurse(node)
    except Exception:  # noqa: BLE001
        return []
    return leaves


def parse_columns_for_job(
    *,
    job_id: str,
    sql: str,
    dst_asset_id: str,
    dst_columns: list[str],
    columns_by_asset: dict[str, list[str]],
    default_project: str,
) -> tuple[list[ColumnLineageRow], str]:
    """단일 query → 컬럼 lineage row 리스트.

    Args:
        default_project: 2-part(`dataset.table`) 참조를 보정할 프로젝트.
            job 이 실행된 프로젝트를 넘긴다 (_qualify_default_project 참고).

    Returns:
        (rows, status): status ∈ {'ok', 'too_large', 'no_dst_schema',
                                  'timeout', 'parse_fail'}
    """
    if len(sql.encode("utf-8")) > QUERY_MAX_BYTES:
        return [], "too_large"
    if not dst_columns:
        return [], "no_dst_schema"

    rows: list[ColumnLineageRow] = []
    is_star = _is_select_star(sql)
    start = time.time()

    # SQL 파싱은 query당 1회 (sqlglot.lineage는 매 호출 re-parse하므로 직접 파싱 후 재사용).
    try:
        parsed = sqlglot.parse_one(sql, dialect="bigquery")
    except sqlglot.errors.ParseError:
        return [], "parse_fail"
    except Exception as e:  # noqa: BLE001
        logger.debug("sqlglot parse failed for %s: %s", dst_asset_id, e)
        return [], "parse_fail"

    # Q-X: default project 생략한 2-part 참조 보정 (no_refs 55% 의 주원인).
    _qualify_default_project(parsed, default_project)

    # query에 등장하는 BQ 테이블만 추려서 minimal schema 빌드.
    # 567K 자산 전체 dict 를 넘기면 sqlglot 이 호출마다 MappingSchema 를
    # 재빌드해 1쿼리당 수십 초가 들어감 → 이 우회로 호출당 ms 단위로 떨어짐.
    refs = _extract_referenced_tables(parsed)
    sqlglot_schema = _build_minimal_schema(refs, columns_by_asset)
    # Q-W 이름 매칭 폴백용 src 후보 (dst 자신 제외는 매칭 함수에서 처리).
    ref_asset_ids = [f"{c}.{d}.{t}" for (c, d, t) in refs]

    # SIGALRM 가드 — 단일 sqlglot.lineage() 호출이 hang 한 케이스 강제 중단.
    use_alarm = _can_use_alarm()
    prev_handler = None
    if use_alarm:
        prev_handler = signal.signal(signal.SIGALRM, _sqlglot_alarm_handler)

    try:
        for col in dst_columns:
            if time.time() - start > PARSE_TIMEOUT_SEC:
                return [], "timeout"
            try:
                if use_alarm:
                    signal.alarm(SINGLE_CALL_TIMEOUT_SEC)
                try:
                    node = sqlglot_lineage(col, parsed, schema=sqlglot_schema, dialect="bigquery")
                finally:
                    if use_alarm:
                        signal.alarm(0)
            except _SqlglotCallTimeout:
                logger.info(
                    "sqlglot.lineage hard timeout (>%ss) on %s.%s — skipping query",
                    SINGLE_CALL_TIMEOUT_SEC, dst_asset_id, col,
                )
                return [], "timeout"
            except sqlglot.errors.ParseError:
                return [], "parse_fail"
            except Exception as e:  # noqa: BLE001
                logger.debug("sqlglot lineage failed for %s.%s: %s", dst_asset_id, col, e)
                continue

            leaves = _walk_leaves(node)
            if not leaves:
                # Q-W: SELECT * 인데 sqlglot 이 leaf 를 못 잡으면 이름 매칭 폴백 시도.
                if is_star:
                    match = _match_src_by_name(
                        col, ref_asset_ids, dst_asset_id, columns_by_asset
                    )
                    if match is not None:
                        src_asset, src_col = match
                        rows.append(
                            ColumnLineageRow(
                                src_asset_id=src_asset,
                                src_column=src_col,
                                dst_asset_id=dst_asset_id,
                                dst_column=col,
                                confidence=NAME_MATCH_CONFIDENCE,
                                parser=NAME_MATCH_PARSER,
                                evidence_job_id=job_id,
                            )
                        )
                        continue
                # 추적 실패: SELECT *면 0.7 (dst 컬럼 매핑), 아니면 0.5
                confidence = 0.7 if is_star else 0.5
                rows.append(
                    ColumnLineageRow(
                        src_asset_id=None,
                        src_column=None,
                        dst_asset_id=dst_asset_id,
                        dst_column=col,
                        confidence=confidence,
                        evidence_job_id=job_id,
                    )
                )
                continue

            # 추적 성공 (각 leaf 1행). SELECT *면 0.7, 아니면 1.0
            confidence = 0.7 if is_star else 1.0
            for src_asset, src_col in leaves:
                rows.append(
                    ColumnLineageRow(
                        src_asset_id=src_asset,
                        src_column=src_col,
                        dst_asset_id=dst_asset_id,
                        dst_column=col,
                        confidence=confidence,
                        evidence_job_id=job_id,
                    )
                )
    finally:
        if use_alarm:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, prev_handler)

    return rows, "ok"


def build_rows(
    *,
    audit_rows: Iterable[dict],
    columns_by_asset: dict[str, list[str]],
    progress_every: int = 100,
    slow_threshold_sec: float = 1.0,
) -> tuple[list[ColumnLineageRow], ParseStats]:
    """전일 audit jobs를 훑어서 컬럼 lineage row 리스트 생성.

    Args:
        audit_rows: dict 리스트. 키: job_id, query_excerpt, destination_table (dict),
                    project_id (job 실행 프로젝트).
                    destination_table은 {project_id, dataset_id, table_id} 형태.
                    project_id 가 없으면 destination_table.project_id 로 폴백한다 —
                    2-part 참조 보정의 기준 프로젝트라 잘못 잡으면 lineage 가 오염된다.
        columns_by_asset: BQ 자산 컬럼 dict (asset_id → [column_name])
        progress_every: N건마다 진행 로그 출력 (기본 100).
        slow_threshold_sec: 단일 query 처리가 이 시간을 넘으면 별도 INFO 로그.
    """
    stats = ParseStats()
    all_rows: list[ColumnLineageRow] = []

    audit_list = list(audit_rows)
    total = len(audit_list)
    overall_start = time.time()

    for idx, row in enumerate(audit_list, start=1):
        stats.jobs_total += 1
        sql = (row.get("query_excerpt") or "").strip()
        if not sql:
            continue

        dst = row.get("destination_table") or {}
        if not (dst.get("table_id") and dst.get("dataset_id") and dst.get("project_id")):
            continue
        dst_asset_id = f"{dst['project_id']}.{dst['dataset_id']}.{dst['table_id']}"
        dst_columns = columns_by_asset.get(dst_asset_id, [])

        if _is_select_star(sql):
            stats.jobs_select_star += 1

        # 2-part 참조 보정 기준 = job 이 실행된 프로젝트. 없으면 dst 프로젝트로 폴백
        # (job 은 통상 자기가 쓰는 프로젝트에서 실행되므로 합리적 근사).
        default_project = row.get("project_id") or dst["project_id"]

        t_query = time.time()
        result_rows, status = parse_columns_for_job(
            job_id=row.get("job_id", ""),
            sql=sql,
            dst_asset_id=dst_asset_id,
            dst_columns=dst_columns,
            columns_by_asset=columns_by_asset,
            default_project=default_project,
        )
        elapsed = time.time() - t_query

        if status == "too_large":
            stats.jobs_too_large += 1
        elif status == "no_dst_schema":
            stats.jobs_no_dst_schema += 1
        elif status == "timeout":
            stats.jobs_timeout += 1
        elif status == "parse_fail":
            stats.jobs_parse_fail += 1
        elif status == "ok":
            stats.jobs_ok += 1

        for rr in result_rows:
            if rr.parser == NAME_MATCH_PARSER:
                stats.rows_name_matched += 1
        all_rows.extend(result_rows)

        if elapsed > slow_threshold_sec:
            logger.info(
                "slow query: %.2fs status=%s dst=%s cols=%d sql_bytes=%d job=%s",
                elapsed, status, dst_asset_id, len(dst_columns),
                len(sql.encode("utf-8")), row.get("job_id", ""),
            )

        if idx % progress_every == 0 or idx == total:
            elapsed_total = time.time() - overall_start
            rate = idx / elapsed_total if elapsed_total > 0 else 0
            eta = (total - idx) / rate if rate > 0 else float("inf")
            logger.info(
                "progress %d/%d (%.1f%%) ok=%d to=%d pf=%d tl=%d nds=%d rows=%d "
                "elapsed=%.0fs rate=%.1f/s eta=%.0fs",
                idx, total, 100.0 * idx / total,
                stats.jobs_ok, stats.jobs_timeout, stats.jobs_parse_fail,
                stats.jobs_too_large, stats.jobs_no_dst_schema, len(all_rows),
                elapsed_total, rate, eta,
            )

    stats.rows_emitted = len(all_rows)
    return all_rows, stats


def stats_summary(stats: ParseStats) -> str:
    return (
        f"jobs_total={stats.jobs_total} ok={stats.jobs_ok} "
        f"too_large={stats.jobs_too_large} parse_fail={stats.jobs_parse_fail} "
        f"timeout={stats.jobs_timeout} no_dst_schema={stats.jobs_no_dst_schema} "
        f"select_star={stats.jobs_select_star} rows={stats.rows_emitted} "
        f"name_matched={stats.rows_name_matched}"
    )
