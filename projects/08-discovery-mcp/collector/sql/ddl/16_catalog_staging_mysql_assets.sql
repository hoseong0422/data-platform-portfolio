CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_staging_mysql_assets` (
  asset_id        STRING NOT NULL OPTIONS(description="자산 고유 식별자. mysql:{db_alias}.{table} — 기존 embulk mysql_table 과 동일 키라 MERGE 시 자연 결합"),
  db_alias        STRING OPTIONS(description="config/db_alias_map.yml 기준 DB 별칭 (secret name → alias)"),
  source_database STRING OPTIONS(description="실제 MySQL schema(database) 명. db_alias 와 다를 수 있어 별도 보관"),
  table_name      STRING OPTIONS(description="MySQL 테이블명"),
  table_type      STRING OPTIONS(description="BASE TABLE | VIEW"),
  engine          STRING OPTIONS(description="스토리지 엔진 (InnoDB 등)"),
  table_rows      INT64 OPTIONS(description="information_schema.TABLES.TABLE_ROWS (엔진 통계 기반 근사치)"),
  table_comment   STRING OPTIONS(description="TABLE_COMMENT. catalog_assets.description 으로 승격"),
  create_time     TIMESTAMP OPTIONS(description="테이블 생성 시각 (CREATE_TIME)"),
  update_time     TIMESTAMP OPTIONS(description="테이블 최종 변경 시각 (UPDATE_TIME, NULL 가능)"),
  snapshot_date   DATE NOT NULL OPTIONS(description="스냅샷 일자 (KST). 파티션 키. 동일 일자 재수집은 WRITE_TRUNCATE")
)
PARTITION BY snapshot_date
CLUSTER BY db_alias, asset_id
OPTIONS(description="MySQL information_schema 직접수집 — 테이블 단위 스냅샷 (Q-Y). mysql_assets_finalize MERGE 입력. 수집기: discovery/scripts/collect_mysql_schema.py");
