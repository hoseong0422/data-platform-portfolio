-- mysql_table phantom 자산 정리 (Q-Y, B1) — 1회성 마이그레이션 클린업
--
-- 배경: embulk_assets.sql 가 과거 catalog_embulk_configs.source_table 로 mysql_table
-- 자산을 INSERT 하던 시절, custom_query 잡의 source_table 은 실재하지 않는 가상
-- 테이블명(advertisements_append / ads_hourly / *_snapshot 등)이라 phantom 자산이
-- 생성됐다. 이제 mysql_table 자산은 MySQL 직접수집(mysql_assets_finalize)이 단독
-- 소유하고 embulk 는 신규 자산을 만들지 않으므로(embulk_assets.sql B1 수정), 기존
-- phantom 을 제거한다.
--
-- 식별 기준: asset_type='mysql_table' AND metadata.$.mysql IS NULL
--   → MySQL 직접수집이 한 번도 확인하지 못한(=실존하지 않거나 collector 미커버)
--     mysql_table 자산. 실제 소스 테이블은 mysql_embulk 컬럼 lineage 로 연결돼 있다.
--
-- 적용 대상: analytics-project.data_catalog (Discovery MCP 서비스 카탈로그).
--   lab-project 은 레거시(은퇴 예정)라 정리하지 않는다.
--
-- 안전성: 대상 phantom 은 현재 catalog_columns 0행 / catalog_lineage(_columns) 0건
--   (조사 완료). 아래 cascade DELETE 는 재실행/방어용 — 자산 삭제 전에 먼저 수행한다.
--
-- 멱등: 기준식이 곧 대상이라 반복 실행해도 동일 결과(이미 지워졌으면 0행).

-- 1) phantom 에 달린 컬럼 (방어적 — 현재 0행)
DELETE FROM `analytics-project.data_catalog.catalog_columns`
WHERE asset_id IN (
  SELECT asset_id FROM `analytics-project.data_catalog.catalog_assets`
  WHERE asset_type = 'mysql_table' AND JSON_QUERY(metadata, '$.mysql') IS NULL
);

-- 2) phantom 이 src/dst 인 asset-level lineage (방어적 — 현재 0건)
DELETE FROM `analytics-project.data_catalog.catalog_lineage`
WHERE src_asset_id IN (
        SELECT asset_id FROM `analytics-project.data_catalog.catalog_assets`
        WHERE asset_type = 'mysql_table' AND JSON_QUERY(metadata, '$.mysql') IS NULL)
   OR dst_asset_id IN (
        SELECT asset_id FROM `analytics-project.data_catalog.catalog_assets`
        WHERE asset_type = 'mysql_table' AND JSON_QUERY(metadata, '$.mysql') IS NULL);

-- 3) phantom 이 src/dst 인 column-level lineage (방어적 — 현재 0건)
DELETE FROM `analytics-project.data_catalog.catalog_lineage_columns`
WHERE src_asset_id IN (
        SELECT asset_id FROM `analytics-project.data_catalog.catalog_assets`
        WHERE asset_type = 'mysql_table' AND JSON_QUERY(metadata, '$.mysql') IS NULL)
   OR dst_asset_id IN (
        SELECT asset_id FROM `analytics-project.data_catalog.catalog_assets`
        WHERE asset_type = 'mysql_table' AND JSON_QUERY(metadata, '$.mysql') IS NULL);

-- 4) phantom 자산 본체 제거 (반드시 1~3 이후)
DELETE FROM `analytics-project.data_catalog.catalog_assets`
WHERE asset_type = 'mysql_table' AND JSON_QUERY(metadata, '$.mysql') IS NULL;
