-- catalog_columns: 오늘자 staging을 현재 상태로 MERGE
-- 파라미터: @snapshot_date
-- 주의: columns_diff_history 이후에 실행되어야 함 (이전 상태 비교용)
--
-- 2단계: (1) 오늘자 staging에 있는 asset_id 범위에서 사라진 컬럼 사전 DELETE
--        (2) staging → catalog_columns MERGE (UPSERT only)
-- 이유: BQ MERGE의 WHEN NOT MATCHED BY SOURCE 절은 correlated subquery 미지원.

DELETE FROM `analytics-project.data_catalog.catalog_columns` T
WHERE T.asset_id IN (
  SELECT DISTINCT asset_id
  FROM `analytics-project.data_catalog.catalog_staging_columns`
  WHERE snapshot_date = @snapshot_date
)
AND NOT EXISTS (
  SELECT 1
  FROM `analytics-project.data_catalog.catalog_staging_columns` S
  WHERE S.snapshot_date = @snapshot_date
    AND S.asset_id      = T.asset_id
    AND S.column_name   = T.column_name
);

MERGE `analytics-project.data_catalog.catalog_columns` T
USING (
  SELECT
    asset_id, column_name, ordinal_position,
    data_type, is_nullable,
    is_partitioning_column, clustering_ordinal_position,
    description,
    CURRENT_TIMESTAMP() AS last_seen_at
  FROM `analytics-project.data_catalog.catalog_staging_columns`
  WHERE snapshot_date = @snapshot_date
) S
ON T.asset_id = S.asset_id AND T.column_name = S.column_name
WHEN MATCHED THEN UPDATE SET
  ordinal_position            = S.ordinal_position,
  data_type                   = S.data_type,
  is_nullable                 = S.is_nullable,
  is_partitioning_column      = S.is_partitioning_column,
  clustering_ordinal_position = S.clustering_ordinal_position,
  description                 = S.description,
  last_seen_at                = S.last_seen_at
WHEN NOT MATCHED THEN
  INSERT (
    asset_id, column_name, ordinal_position,
    data_type, is_nullable,
    is_partitioning_column, clustering_ordinal_position,
    description, last_seen_at
  )
  VALUES (
    S.asset_id, S.column_name, S.ordinal_position,
    S.data_type, S.is_nullable,
    S.is_partitioning_column, S.clustering_ordinal_position,
    S.description, S.last_seen_at
  );
