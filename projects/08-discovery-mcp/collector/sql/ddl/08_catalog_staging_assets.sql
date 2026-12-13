CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_staging_assets` (
  asset_id            STRING NOT NULL OPTIONS(description="자산 고유 식별자 (catalog_assets.asset_id 와 동일 규칙)"),
  asset_type          STRING NOT NULL OPTIONS(description="자산 유형. bq_table | bq_view | bq_materialized_view | bq_external 등"),
  display_name        STRING OPTIONS(description="UI 표시용 이름"),
  project_or_account  STRING OPTIONS(description="자산 소속 식별자 (BQ project_id 등)"),
  namespace           STRING OPTIONS(description="중간 분류 (BQ dataset_id 등)"),
  name                STRING OPTIONS(description="자산 짧은 이름 (테이블명 등)"),
  description         STRING OPTIONS(description="자산 설명 (BQ 테이블 description)"),
  url                 STRING OPTIONS(description="자산 원본 URL (BQ 콘솔 deeplink)"),
  metadata            JSON OPTIONS(description="자산별 부가 정보 JSON"),
  bq_creation_time    TIMESTAMP OPTIONS(description="BQ 테이블 생성 시각 (INFORMATION_SCHEMA.TABLES.creation_time)"),
  bq_last_modified    TIMESTAMP OPTIONS(description="BQ 테이블 최종 수정 시각"),
  total_rows          INT64 OPTIONS(description="BQ 테이블 row 수 (INFORMATION_SCHEMA.TABLE_STORAGE.total_rows)"),
  total_logical_bytes INT64 OPTIONS(description="BQ 테이블 logical bytes"),
  snapshot_date       DATE NOT NULL OPTIONS(description="스냅샷 일자 (KST). 파티션 키")
)
PARTITION BY snapshot_date
CLUSTER BY asset_type, asset_id
OPTIONS(description="오늘자 BQ 자산 메타 스냅샷. catalog_assets finalize 의 입력.");
