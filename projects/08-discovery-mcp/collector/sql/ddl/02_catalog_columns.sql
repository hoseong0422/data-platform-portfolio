CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_columns` (
  asset_id                     STRING NOT NULL OPTIONS(description="소속 자산의 asset_id (catalog_assets FK)"),
  column_name                  STRING NOT NULL OPTIONS(description="컬럼명. STRUCT/RECORD 하위는 dot path 표기 (예: payload.user.id)"),
  ordinal_position             INT64 OPTIONS(description="INFORMATION_SCHEMA 기준 순서 (1-base)"),
  data_type                    STRING OPTIONS(description="컬럼 데이터 타입 문자열. BQ=STRING/INT64/STRUCT<...>/ARRAY<...> 등, MySQL=COLUMN_TYPE(예: varchar(255), bigint)"),
  is_nullable                  STRING OPTIONS(description="NULL 허용 여부. YES | NO"),
  is_partitioning_column       BOOL OPTIONS(description="파티션 키 여부"),
  clustering_ordinal_position  INT64 OPTIONS(description="클러스터 키 순서 (1-base). NULL이면 비클러스터 컬럼"),
  description                  STRING OPTIONS(description="원본 컬럼 description (BQ 컬럼 description 또는 MySQL COLUMN_COMMENT)"),
  last_seen_at                 TIMESTAMP OPTIONS(description="가장 최근 수집 시각")
)
CLUSTER BY asset_id
OPTIONS(description="자산(BQ/MySQL)의 컬럼 메타데이터 현재 상태. (asset_id, column_name) 단일 키로 MERGE 갱신. 삭제 컬럼은 제거(이력은 catalog_columns_history).");
