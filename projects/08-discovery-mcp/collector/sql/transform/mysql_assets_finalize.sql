-- catalog_assets: MySQL 스키마 직접 수집(staging_mysql_assets) → mysql_table 자산 MERGE
-- 파라미터: @snapshot_date (KST, staging 적재 일자)
--
-- Q-Y 구현 #3. asset_id = mysql:{db_alias}.{table} 로 기존 embulk_assets 의 mysql_table 과 동일.
-- 따라서 대부분 MATCHED 경로를 타며, 다음 두 가지를 보존한다:
--   1) description = COALESCE(S.table_comment, T.description)  — TABLE_COMMENT 우선, 없으면 기존 유지
--   2) metadata    = JSON_SET(T.metadata, '$.mysql', ...)      — embulk 가 채운 top-level 키
--      (embulk_dag_ids / bq_targets 등)를 덮어쓰지 않고 '$.mysql' 하위에만 스키마 정보 병합
--
-- PK 컬럼은 staging_mysql_columns(COLUMN_KEY='PRI')에서 집계해 metadata.$.mysql.primary_key 로 보관.
-- (catalog_columns 에는 metadata 컬럼이 없어 컬럼 단위 PK 플래그는 미보관 — DDL 확장 과제 #2)

MERGE `analytics-project.data_catalog.catalog_assets` T
USING (
  SELECT
    a.asset_id,
    a.table_name,
    a.db_alias,
    a.source_database,
    -- 빈 문자열은 수집 스크립트에서 NULL 처리됨
    a.table_comment,
    a.create_time,
    a.update_time,
    TO_JSON(STRUCT(
      a.source_database AS source_database,   -- 실제 MySQL schema 명 (db_alias 와 다를 수 있음)
      a.table_type      AS table_type,
      a.engine          AS engine,
      a.table_rows      AS table_rows,
      pk.primary_key    AS primary_key,
      a.create_time     AS create_time,
      a.update_time     AS update_time
    )) AS mysql_meta
  FROM `analytics-project.data_catalog.catalog_staging_mysql_assets` a
  LEFT JOIN (
    SELECT asset_id, ARRAY_AGG(column_name ORDER BY ordinal_position) AS primary_key
    FROM `analytics-project.data_catalog.catalog_staging_mysql_columns`
    WHERE snapshot_date = @snapshot_date
      AND column_key = 'PRI'
    GROUP BY asset_id
  ) pk USING (asset_id)
  WHERE a.snapshot_date = @snapshot_date
) S
ON T.asset_id = S.asset_id
WHEN MATCHED THEN UPDATE SET
  asset_type         = 'mysql_table',
  display_name       = S.table_name,
  project_or_account = S.db_alias,
  namespace          = S.source_database,
  name               = S.table_name,
  description        = COALESCE(S.table_comment, T.description),
  metadata           = JSON_SET(COALESCE(T.metadata, JSON '{}'), '$.mysql', S.mysql_meta),
  last_seen_at       = CURRENT_TIMESTAMP(),
  last_modified_at   = COALESCE(S.update_time, S.create_time, T.last_modified_at)
WHEN NOT MATCHED THEN
  INSERT (
    asset_id, asset_type, display_name,
    project_or_account, namespace, name,
    owners, tags, description, url, metadata,
    first_seen_at, last_seen_at, last_modified_at
  )
  VALUES (
    S.asset_id, 'mysql_table', S.table_name,
    S.db_alias, S.source_database, S.table_name,
    NULL, NULL, S.table_comment, NULL,
    JSON_SET(JSON '{}', '$.mysql', S.mysql_meta),
    COALESCE(S.create_time, CURRENT_TIMESTAMP()),
    CURRENT_TIMESTAMP(),
    COALESCE(S.update_time, S.create_time)
  );
