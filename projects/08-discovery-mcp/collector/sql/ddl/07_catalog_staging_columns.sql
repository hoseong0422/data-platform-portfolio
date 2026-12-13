CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_staging_columns` (
  asset_id                     STRING NOT NULL OPTIONS(description="소속 자산의 asset_id"),
  column_name                  STRING NOT NULL OPTIONS(description="컬럼명 (RECORD 하위는 dot path)"),
  ordinal_position             INT64 OPTIONS(description="INFORMATION_SCHEMA 기준 순서 (1-base)"),
  data_type                    STRING OPTIONS(description="BQ 데이터 타입 문자열"),
  is_nullable                  STRING OPTIONS(description="NULL 허용 여부. YES | NO"),
  is_partitioning_column       BOOL OPTIONS(description="파티션 키 여부"),
  clustering_ordinal_position  INT64 OPTIONS(description="클러스터 키 순서 (1-base, NULL이면 비클러스터)"),
  description                  STRING OPTIONS(description="원본 BQ 컬럼 description"),
  snapshot_date                DATE NOT NULL OPTIONS(description="스냅샷 일자 (KST). 파티션 키, 동일 날짜 재실행 시 DELETE+INSERT")
)
PARTITION BY snapshot_date
CLUSTER BY asset_id
OPTIONS(description="오늘자 BQ 컬럼 메타 스냅샷. catalog_columns finalize 와 catalog_columns_history diff 의 입력.");
