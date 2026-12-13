-- Q-L: BigQuery SEARCH INDEX (asset 검색용)
-- 인덱스 컬럼: asset_id, display_name, description, tags, owners
-- 원본 테이블 250GB 미만이면 무료 tier 사용 가능
CREATE SEARCH INDEX IF NOT EXISTS catalog_assets_search_idx
ON `analytics-project.data_catalog.catalog_assets`(
  asset_id,
  display_name,
  description,
  tags,
  owners
);
