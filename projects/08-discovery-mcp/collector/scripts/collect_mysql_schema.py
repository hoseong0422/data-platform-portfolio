"""Q-Y: MySQL information_schema 직접 수집 → BQ staging 적재 (구현 #1).

DECISIONS.md / HANDOFF.md 의 Q-Y "MySQL 스키마 직접 수집 자산화" 구현 1단계.
마운트된 MySQL DB(현재 17개) 의 `information_schema.TABLES + COLUMNS` 를 직접 조회해
`analytics-project.data_catalog` 의 staging 테이블 2종에 적재한다. 이후 MERGE(#3)가 소비.

  - catalog_staging_mysql_assets   : 테이블 단위 (TABLE_COMMENT/ENGINE/TABLE_ROWS 등)
  - catalog_staging_mysql_columns  : 컬럼 단위 (COLUMN_TYPE/IS_NULLABLE/COLUMN_KEY/COLUMN_COMMENT)

설계 핵심 (DECISIONS.md Q-Y):
  - **utf8mb4 필수** — 미적용 시 한글 코멘트가 '?' 로 깨짐.
  - **secret 값 strip 방어** — 일부 secret 값에 trailing '\\r\\n' 오염 이력. 모든 값 strip.
  - **asset_id = `mysql:{db_alias}.{table}`** — 기존 embulk_assets 의 mysql_table 과 동일 →
    MERGE 시 자연 결합 (db_alias 는 config/db_alias_map.yml 기준).
  - 실제 MySQL database 명은 `source_database` 로 별도 보관.
  - **BQ 인증은 ADC** — `bigquery.Client(project=...)` 가 기본 자격증명을 사용.
    로컬: `gcloud auth application-default login`. in-cluster: Workload Identity.
    SA 키를 하드코딩하지 않으며, `GOOGLE_APPLICATION_CREDENTIALS` 가 설정돼 있으면 그것을 따른다.

DB 접속 정보 (둘 중 하나):
  1) secrets 디렉토리 (기본, K8s Job 용): `--secrets-dir`(기본 /db-secrets) 아래
     `{db_alias}/` 서브디렉토리마다 host/port/user/password/database 파일.
     (K8s secret volume mount 결과물 — 파일명이 곧 secret key)
  2) 단일 DB env (로컬 스모크용): --mysql-host/--mysql-port/... 인자 또는
     MYSQL_HOST/MYSQL_PORT/MYSQL_USER/MYSQL_PASSWORD/MYSQL_DATABASE/MYSQL_DB_ALIAS env.

실행 예:
  # dry-run (적재 없이 접속·추출만 — DB별 테이블/컬럼/코멘트 커버리지 리포트)
  python collect_mysql_schema.py --dry-run

  # 특정 DB 1개만 스모크 (dry-run)
  python collect_mysql_schema.py --dry-run --only service-adb

  # 실제 적재 (analytics-project staging WRITE_TRUNCATE)
  python collect_mysql_schema.py
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("collect_mysql_schema")

# ──────────────────────────────────────────────────────────────────────────────
# 상수
# ──────────────────────────────────────────────────────────────────────────────
CATALOG_PROJECT = os.environ.get("CATALOG_PROJECT", "analytics-project")
CATALOG_DATASET = os.environ.get("CATALOG_DATASET", "data_catalog")
LOCATION        = os.environ.get("CATALOG_LOCATION", "US")

STAGING_ASSETS  = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_staging_mysql_assets"
STAGING_COLUMNS = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_staging_mysql_columns"

DEFAULT_SECRETS_DIR = "/db-secrets"
SECRET_KEYS = ("host", "port", "user", "password", "database")

# MySQL 시스템 스키마 (database 미지정 시 제외)
SYSTEM_SCHEMAS = ("information_schema", "mysql", "performance_schema", "sys")

KST = ZoneInfo("Asia/Seoul")


# ──────────────────────────────────────────────────────────────────────────────
# secret 로딩
# ──────────────────────────────────────────────────────────────────────────────
def _clean(value) -> str:
    """secret 값 위생: trailing/leading 공백·개행 제거 (Q-Y 검증된 오염 방어)."""
    if value is None:
        return ""
    return str(value).strip()


@dataclass
class DbConn:
    db_alias: str
    host: str
    port: int
    user: str
    password: str
    database: str  # secret 의 기본 database (비어 있으면 비시스템 스키마 전체 스캔)


def load_targets_from_secrets_dir(secrets_dir: str) -> list[DbConn]:
    """secrets 디렉토리에서 DB 접속 정보 로드.

    구조: {secrets_dir}/{db_alias}/{host,port,user,password,database}
    (K8s secret volume mount 결과. 파일명이 secret key, 내용이 값.)
    """
    root = Path(secrets_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"secrets dir not found: {secrets_dir}")

    conns: list[DbConn] = []
    for sub in sorted(root.iterdir()):
        if not sub.is_dir():
            continue
        alias = sub.name
        vals: dict[str, str] = {}
        for key in SECRET_KEYS:
            f = sub / key
            vals[key] = _clean(f.read_text(encoding="utf-8")) if f.exists() else ""
        if not vals["host"] or not vals["password"]:
            log.warning("skip %s: host/password 누락 (DB 자격증명 아님)", alias)
            continue
        conns.append(
            DbConn(
                db_alias=alias,
                host=vals["host"],
                port=int(vals["port"] or 3306),
                user=vals["user"],
                password=vals["password"],
                database=vals["database"],
            )
        )
    return conns


def load_target_from_env(args) -> list[DbConn]:
    """단일 DB env/인자 로딩 (로컬 스모크용)."""
    host = _clean(args.mysql_host or os.environ.get("MYSQL_HOST"))
    if not host:
        return []
    return [
        DbConn(
            db_alias=_clean(args.db_alias or os.environ.get("MYSQL_DB_ALIAS") or "local"),
            host=host,
            port=int(_clean(args.mysql_port or os.environ.get("MYSQL_PORT") or "3306")),
            user=_clean(args.mysql_user or os.environ.get("MYSQL_USER")),
            password=_clean(args.mysql_password or os.environ.get("MYSQL_PASSWORD")),
            database=_clean(args.mysql_database or os.environ.get("MYSQL_DATABASE")),
        )
    ]


# ──────────────────────────────────────────────────────────────────────────────
# MySQL 스캔
# ──────────────────────────────────────────────────────────────────────────────
TABLES_SQL = """
SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, ENGINE, TABLE_ROWS,
       TABLE_COMMENT, CREATE_TIME, UPDATE_TIME
FROM information_schema.TABLES
WHERE TABLE_SCHEMA IN ({placeholders})
  -- 자산 아님: _ 로 시작(백업/내부, 예: _user_accounts_old) + LOAD_TEMP_ 제외
  AND LEFT(TABLE_NAME, 1) <> '_'
  AND LEFT(TABLE_NAME, 10) <> 'LOAD_TEMP_'
ORDER BY TABLE_SCHEMA, TABLE_NAME
"""

COLUMNS_SQL = """
SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION, COLUMN_TYPE,
       DATA_TYPE, IS_NULLABLE, COLUMN_KEY, COLUMN_DEFAULT, COLUMN_COMMENT
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA IN ({placeholders})
  -- 자산 아님: _ 로 시작(백업/내부) + LOAD_TEMP_ 제외 (TABLES_SQL 과 동일 기준)
  AND LEFT(TABLE_NAME, 1) <> '_'
  AND LEFT(TABLE_NAME, 10) <> 'LOAD_TEMP_'
ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION
"""


@dataclass
class ScanStats:
    db_alias: str
    schemas: list[str] = field(default_factory=list)
    tables: int = 0
    columns: int = 0
    cols_with_comment: int = 0
    error: str | None = None

    @property
    def comment_pct(self) -> float:
        return (self.cols_with_comment / self.columns * 100.0) if self.columns else 0.0


def _resolve_schemas(cur, conn: DbConn) -> list[str]:
    """스캔 대상 스키마 결정. secret 에 database 가 있으면 그것만, 없으면 비시스템 전체."""
    if conn.database:
        return [conn.database]
    cur.execute(
        "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
        "WHERE SCHEMA_NAME NOT IN (%s, %s, %s, %s)",
        SYSTEM_SCHEMAS,
    )
    return [r["SCHEMA_NAME"] for r in cur.fetchall()]


def _isofmt(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def scan_db(conn: DbConn, snapshot_date: str) -> tuple[list[dict], list[dict], ScanStats]:
    """단일 DB 스캔 → (asset_rows, column_rows, stats). DB별 격리: 예외는 stats.error 로 캡처."""
    import pymysql
    import pymysql.cursors

    stats = ScanStats(db_alias=conn.db_alias)
    asset_rows: list[dict] = []
    column_rows: list[dict] = []

    kwargs = dict(
        host=conn.host,
        port=conn.port,
        user=conn.user,
        password=conn.password,
        charset="utf8mb4",            # 한글 코멘트 보존 (Q-Y 필수)
        connect_timeout=30,
        read_timeout=300,
        cursorclass=pymysql.cursors.DictCursor,
    )
    if conn.database:
        kwargs["database"] = conn.database

    try:
        with pymysql.connect(**kwargs) as mysql_conn:
            with mysql_conn.cursor() as cur:
                schemas = _resolve_schemas(cur, conn)
                stats.schemas = schemas
                if not schemas:
                    return [], [], stats

                ph = ", ".join(["%s"] * len(schemas))

                cur.execute(TABLES_SQL.format(placeholders=ph), schemas)
                for r in cur.fetchall():
                    table = r["TABLE_NAME"]
                    asset_rows.append(
                        {
                            "asset_id": f"mysql:{conn.db_alias}.{table}",
                            "db_alias": conn.db_alias,
                            "source_database": r["TABLE_SCHEMA"],
                            "table_name": table,
                            "table_type": r["TABLE_TYPE"],
                            "engine": r["ENGINE"],
                            "table_rows": int(r["TABLE_ROWS"]) if r["TABLE_ROWS"] is not None else None,
                            "table_comment": (r["TABLE_COMMENT"] or None),
                            "create_time": _isofmt(r["CREATE_TIME"]),
                            "update_time": _isofmt(r["UPDATE_TIME"]),
                            "snapshot_date": snapshot_date,
                        }
                    )
                stats.tables = len(asset_rows)

                cur.execute(COLUMNS_SQL.format(placeholders=ph), schemas)
                for r in cur.fetchall():
                    table = r["TABLE_NAME"]
                    comment = r["COLUMN_COMMENT"] or None
                    if comment:
                        stats.cols_with_comment += 1
                    column_rows.append(
                        {
                            "asset_id": f"mysql:{conn.db_alias}.{table}",
                            "db_alias": conn.db_alias,
                            "source_database": r["TABLE_SCHEMA"],
                            "table_name": table,
                            "column_name": r["COLUMN_NAME"],
                            "ordinal_position": int(r["ORDINAL_POSITION"]) if r["ORDINAL_POSITION"] is not None else None,
                            "column_type": r["COLUMN_TYPE"],   # 예: varchar(255)
                            "data_type": r["DATA_TYPE"],       # 예: varchar
                            "is_nullable": r["IS_NULLABLE"],   # YES/NO
                            "column_key": (r["COLUMN_KEY"] or None),  # PRI/UNI/MUL/''
                            "column_default": _isofmt(r["COLUMN_DEFAULT"]),
                            "column_comment": comment,
                            "snapshot_date": snapshot_date,
                        }
                    )
                stats.columns = len(column_rows)
    except Exception as e:  # DB별 실패 격리 — 한 DB 실패가 전체를 죽이지 않음
        stats.error = f"{type(e).__name__}: {e}"
        log.error("[%s] scan 실패: %s", conn.db_alias, stats.error)
        return [], [], stats

    log.info(
        "[%s] schemas=%s tables=%d columns=%d comment=%.1f%%",
        conn.db_alias, ",".join(stats.schemas), stats.tables, stats.columns, stats.comment_pct,
    )
    return asset_rows, column_rows, stats


# ──────────────────────────────────────────────────────────────────────────────
# BQ 적재 (ADC)
# ──────────────────────────────────────────────────────────────────────────────
ASSETS_SCHEMA = [
    ("asset_id", "STRING", "REQUIRED"),
    ("db_alias", "STRING", "NULLABLE"),
    ("source_database", "STRING", "NULLABLE"),
    ("table_name", "STRING", "NULLABLE"),
    ("table_type", "STRING", "NULLABLE"),
    ("engine", "STRING", "NULLABLE"),
    ("table_rows", "INT64", "NULLABLE"),
    ("table_comment", "STRING", "NULLABLE"),
    ("create_time", "TIMESTAMP", "NULLABLE"),
    ("update_time", "TIMESTAMP", "NULLABLE"),
    ("snapshot_date", "DATE", "REQUIRED"),
]

COLUMNS_SCHEMA = [
    ("asset_id", "STRING", "REQUIRED"),
    ("db_alias", "STRING", "NULLABLE"),
    ("source_database", "STRING", "NULLABLE"),
    ("table_name", "STRING", "NULLABLE"),
    ("column_name", "STRING", "REQUIRED"),
    ("ordinal_position", "INT64", "NULLABLE"),
    ("column_type", "STRING", "NULLABLE"),
    ("data_type", "STRING", "NULLABLE"),
    ("is_nullable", "STRING", "NULLABLE"),
    ("column_key", "STRING", "NULLABLE"),
    ("column_default", "STRING", "NULLABLE"),
    ("column_comment", "STRING", "NULLABLE"),
    ("snapshot_date", "DATE", "REQUIRED"),
]


def _bq_schema(spec):
    from google.cloud import bigquery
    return [bigquery.SchemaField(n, t, mode=m) for (n, t, m) in spec]


def load_to_bq(table_id: str, rows: list[dict], schema_spec, clustering_fields: list[str]) -> None:
    """staging 테이블에 WRITE_TRUNCATE 적재 (없으면 생성). 인증은 ADC.

    파티션(snapshot_date)/클러스터링을 명시해 정식 DDL(sql/ddl/16,17)과 일치시킨다 —
    DDL 로 사전 생성돼 있으면 WRITE_TRUNCATE 가 그 정의를 보존하고, 미생성이면 동일 정의로 생성.
    """
    from google.cloud import bigquery

    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)
    job_config = bigquery.LoadJobConfig(
        schema=_bq_schema(schema_spec),
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        create_disposition=bigquery.CreateDisposition.CREATE_IF_NEEDED,
        source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
        time_partitioning=bigquery.TimePartitioning(field="snapshot_date"),
        clustering_fields=clustering_fields,
    )
    job = client.load_table_from_json(rows, table_id, job_config=job_config)
    job.result()
    log.info("적재 완료: %s ← %d rows", table_id, len(rows))


# ──────────────────────────────────────────────────────────────────────────────
# main
# ──────────────────────────────────────────────────────────────────────────────
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="MySQL information_schema → analytics-project staging 수집")
    p.add_argument("--dry-run", action="store_true",
                   help="BQ 적재 없이 접속·추출만 수행하고 DB별 커버리지 리포트 출력")
    p.add_argument("--secrets-dir", default=os.environ.get("DB_SECRETS_DIR", DEFAULT_SECRETS_DIR),
                   help=f"DB secret 디렉토리 (기본 {DEFAULT_SECRETS_DIR})")
    p.add_argument("--only", action="append", default=None,
                   help="이 db_alias 만 스캔 (반복 지정 가능). 스모크용")
    p.add_argument("--snapshot-date", default=None, help="스냅샷 일자 (KST 기준, 기본 오늘)")
    # 단일 DB 로컬 스모크
    p.add_argument("--mysql-host", default=None)
    p.add_argument("--mysql-port", default=None)
    p.add_argument("--mysql-user", default=None)
    p.add_argument("--mysql-password", default=None)
    p.add_argument("--mysql-database", default=None)
    p.add_argument("--db-alias", default=None)
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    snapshot_date = args.snapshot_date or dt.datetime.now(tz=KST).date().isoformat()

    # 1) 대상 DB 결정 — 단일 env 우선, 없으면 secrets 디렉토리
    conns = load_target_from_env(args)
    source = "env(single)"
    if not conns:
        conns = load_targets_from_secrets_dir(args.secrets_dir)
        source = f"secrets-dir({args.secrets_dir})"
    if args.only:
        only = set(args.only)
        conns = [c for c in conns if c.db_alias in only]
    if not conns:
        log.error("스캔 대상 DB 0개. (source=%s, --only=%s)", source, args.only)
        return 2

    log.info("스캔 대상 %d개 DB (source=%s, snapshot=%s, dry_run=%s)",
             len(conns), source, snapshot_date, args.dry_run)

    # 2) 스캔 (DB별 격리)
    all_assets: list[dict] = []
    all_columns: list[dict] = []
    all_stats: list[ScanStats] = []
    for c in conns:
        a, col, st = scan_db(c, snapshot_date)
        all_assets.extend(a)
        all_columns.extend(col)
        all_stats.append(st)

    # 3) 요약 리포트
    ok = [s for s in all_stats if s.error is None]
    failed = [s for s in all_stats if s.error is not None]
    total_cols = sum(s.columns for s in ok)
    total_comment = sum(s.cols_with_comment for s in ok)
    log.info("──────── 스캔 요약 ────────")
    log.info("성공 DB=%d  실패 DB=%d  테이블=%d  컬럼=%d  코멘트보유=%.1f%%",
             len(ok), len(failed), sum(s.tables for s in ok), total_cols,
             (total_comment / total_cols * 100.0) if total_cols else 0.0)
    for s in failed:
        log.warning("  실패 [%s]: %s", s.db_alias, s.error)

    # 4) 적재
    if args.dry_run:
        log.info("dry-run: BQ 적재 생략. (assets=%d, columns=%d 적재 예정이었음)",
                 len(all_assets), len(all_columns))
        # 샘플 1건씩 미리보기
        if all_assets:
            log.info("asset sample: %s", json.dumps(all_assets[0], ensure_ascii=False))
        if all_columns:
            log.info("column sample: %s", json.dumps(all_columns[0], ensure_ascii=False))
    else:
        if not all_assets and not all_columns:
            log.error("적재할 row 0개 — 전체 DB 스캔 실패로 판단. 적재 중단.")
            return 1
        load_to_bq(STAGING_ASSETS, all_assets, ASSETS_SCHEMA, ["db_alias", "asset_id"])
        load_to_bq(STAGING_COLUMNS, all_columns, COLUMNS_SCHEMA, ["asset_id"])

    # 한 DB라도 실패하면 비정상 종료코드 (운영 알림용), 단 적재는 성공분 반영됨
    return 3 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
