-- catalog_staging_columns: 오늘자 BQ 컬럼 메타 스냅샷
-- 파라미터: @snapshot_date (DATE, KST 오늘) / ${SOURCE_PROJECT} (수집 source 프로젝트 id)
-- idempotent: 같은 (snapshot_date, source_project) 재실행 시 DELETE → INSERT
--
-- ${SOURCE_PROJECT} 는 텍스트 치환(식별자), @snapshot_date 는 값 바인딩 — collect/CLAUDE.md 참고.

-- 이 테이블에는 project 컬럼이 없어 asset_id prefix 로 프로젝트를 구분한다.
-- (범위를 안 좁히면 나중에 끝난 프로젝트 task 가 다른 프로젝트 스냅샷을 지운다)
DELETE FROM `analytics-project.data_catalog.catalog_staging_columns`
WHERE snapshot_date = @snapshot_date
  AND STARTS_WITH(asset_id, '${SOURCE_PROJECT}.');

INSERT INTO `analytics-project.data_catalog.catalog_staging_columns` (
  asset_id, column_name, ordinal_position,
  data_type, is_nullable,
  is_partitioning_column, clustering_ordinal_position,
  description, snapshot_date
)
SELECT
  CONCAT(c.table_catalog, '.', c.table_schema, '.', c.table_name)  AS asset_id,
  c.column_name,
  c.ordinal_position,
  c.data_type,
  c.is_nullable,
  COALESCE(c.is_partitioning_column = 'YES', FALSE)                AS is_partitioning_column,
  c.clustering_ordinal_position,
  fields.description                                               AS description,
  @snapshot_date                                                   AS snapshot_date
FROM `${SOURCE_PROJECT}.region-us`.INFORMATION_SCHEMA.COLUMNS c
LEFT JOIN `${SOURCE_PROJECT}.region-us`.INFORMATION_SCHEMA.COLUMN_FIELD_PATHS fields
  ON  fields.table_catalog = c.table_catalog
  AND fields.table_schema  = c.table_schema
  AND fields.table_name    = c.table_name
  AND fields.field_path    = c.column_name
-- 자산 아님: _ 로 시작(백업/내부) + LOAD_TEMP_ (Embulk 적재 임시) 테이블 제외
WHERE NOT STARTS_WITH(c.table_name, '_')
  AND NOT STARTS_WITH(c.table_name, 'LOAD_TEMP_')
  -- 데이터셋 allowlist 가 있는 프로젝트만 렌더링됨 (없으면 빈 문자열)
  ${DATASET_FILTER:c.table_schema}
  -- 수집 대상에서 빼는 데이터셋 (DAG 의 EXCLUDED_DATASETS)
  ${DATASET_EXCLUDE:c.table_schema};
