CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_staging_mysql_columns` (
  asset_id         STRING NOT NULL OPTIONS(description="소속 자산의 asset_id. mysql:{db_alias}.{table}"),
  db_alias         STRING OPTIONS(description="config/db_alias_map.yml 기준 DB 별칭"),
  source_database  STRING OPTIONS(description="실제 MySQL schema(database) 명"),
  table_name       STRING OPTIONS(description="MySQL 테이블명"),
  column_name      STRING NOT NULL OPTIONS(description="컬럼명"),
  ordinal_position INT64 OPTIONS(description="INFORMATION_SCHEMA 기준 순서 (1-base)"),
  column_type      STRING OPTIONS(description="COLUMN_TYPE 전체 표기 (예: varchar(255), bigint, decimal(10,2)). catalog_columns.data_type 으로 적재"),
  data_type        STRING OPTIONS(description="DATA_TYPE 기본형 (예: varchar, bigint)"),
  is_nullable      STRING OPTIONS(description="NULL 허용 여부. YES | NO"),
  column_key       STRING OPTIONS(description="COLUMN_KEY. PRI(기본키) | UNI(유니크) | MUL(인덱스 선두) | '' . PK 는 자산 metadata.$.mysql.primary_key 로 집계"),
  column_default   STRING OPTIONS(description="컬럼 기본값 (COLUMN_DEFAULT)"),
  column_comment   STRING OPTIONS(description="COLUMN_COMMENT. catalog_columns.description 으로 승격"),
  snapshot_date    DATE NOT NULL OPTIONS(description="스냅샷 일자 (KST). 파티션 키")
)
PARTITION BY snapshot_date
CLUSTER BY asset_id
OPTIONS(description="MySQL information_schema 직접수집 — 컬럼 단위 스냅샷 (Q-Y). mysql_columns_finalize MERGE 입력. 수집기: discovery/scripts/collect_mysql_schema.py");
