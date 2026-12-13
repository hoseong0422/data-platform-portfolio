-- catalog_columns: MySQL 스키마 직접 수집(staging_mysql_columns) → 컬럼 메타 MERGE
-- 파라미터: @snapshot_date (KST, staging 적재 일자)
--
-- Q-Y 구현 #3. columns_finalize.sql(BQ용)과 동일한 2단계 패턴:
--   (1) 이번 staging 에 등장한 mysql asset 범위에서 사라진 컬럼 사전 DELETE
--   (2) staging → catalog_columns UPSERT MERGE
-- staging 의 asset_id 는 모두 'mysql:%' 이므로 BQ 컬럼 행은 건드리지 않는다.
--
-- 매핑: data_type = COLUMN_TYPE(예: varchar(255)), is_nullable = IS_NULLABLE(YES/NO),
--       description = COLUMN_COMMENT. MySQL 에 해당 없는 BQ 전용 필드
--       (is_partitioning_column / clustering_ordinal_position)는 NULL.

DELETE FROM `analytics-project.data_catalog.catalog_columns` T
WHERE T.asset_id IN (
  SELECT DISTINCT asset_id
  FROM `analytics-project.data_catalog.catalog_staging_mysql_columns`
  WHERE snapshot_date = @snapshot_date
)
AND NOT EXISTS (
  SELECT 1
  FROM `analytics-project.data_catalog.catalog_staging_mysql_columns` S
  WHERE S.snapshot_date = @snapshot_date
    AND S.asset_id      = T.asset_id
    AND S.column_name   = T.column_name
);

MERGE `analytics-project.data_catalog.catalog_columns` T
USING (
  SELECT
    asset_id,
    column_name,
    ordinal_position,
    column_type                  AS data_type,      -- 예: varchar(255), bigint
    is_nullable,                                     -- YES / NO
    CAST(NULL AS BOOL)           AS is_partitioning_column,
    CAST(NULL AS INT64)          AS clustering_ordinal_position,
    column_comment               AS description,
    CURRENT_TIMESTAMP()          AS last_seen_at
  FROM `analytics-project.data_catalog.catalog_staging_mysql_columns`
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
