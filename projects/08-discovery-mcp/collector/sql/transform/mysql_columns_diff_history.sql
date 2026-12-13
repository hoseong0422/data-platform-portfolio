-- catalog_columns_history: MySQL 컬럼 변경 이력 (Q-Y 보강)
-- 오늘자 staging_mysql_columns vs 어제 상태(catalog_columns 의 mysql: 자산) 비교 → 변경분 append.
-- 파라미터: @snapshot_date (DATE, KST 오늘)
--
-- ⚠️ 반드시 mysql_columns_finalize.sql 보다 "먼저" 실행해야 한다.
--    finalize 가 catalog_columns 의 mysql 행을 오늘자로 덮어쓰기 때문에, 그 전에 diff 를 떠야
--    "어제 vs 오늘" 비교가 성립한다 (BQ columns_diff_history 가 columns_finalize 앞에 오는 것과 동일).
--
-- MySQL 변경은 BQ audit job 과 무관하므로 evidence_* 는 NULL.
-- BQ 전용 필드(partition/cluster)는 MySQL 에 해당 없으므로 비교 대상에서 제외.

INSERT INTO `analytics-project.data_catalog.catalog_columns_history` (
  asset_id, column_name, change_type,
  before_value, after_value,
  evidence_job_id, evidence_user, evidence_ddl,
  observed_at
)
WITH new_cols AS (
  SELECT
    asset_id,
    column_name,
    column_type AS data_type,   -- 예: varchar(255), bigint
    is_nullable,
    column_comment AS description
  FROM `analytics-project.data_catalog.catalog_staging_mysql_columns` s
  WHERE s.snapshot_date = @snapshot_date
),
old_cols AS (
  SELECT
    asset_id, column_name, data_type, is_nullable, description
  FROM `analytics-project.data_catalog.catalog_columns`
  WHERE STARTS_WITH(asset_id, 'mysql:')
),
diffs AS (
  -- column_added
  SELECT
    n.asset_id, n.column_name, 'column_added' AS change_type,
    CAST(NULL AS STRING) AS before_value,
    n.data_type          AS after_value
  FROM new_cols n
  LEFT JOIN old_cols o USING (asset_id, column_name)
  WHERE o.column_name IS NULL

  UNION ALL
  -- column_removed (자산이 이번 스냅샷에 존재할 때만 — 컬럼 단위 삭제.
  --   자산 자체가 사라진 경우는 자산 단위 삭제이므로 제외)
  SELECT
    o.asset_id, o.column_name, 'column_removed',
    o.data_type, NULL
  FROM old_cols o
  LEFT JOIN new_cols n USING (asset_id, column_name)
  WHERE n.column_name IS NULL
    AND o.asset_id IN (SELECT asset_id FROM new_cols)

  UNION ALL
  -- type_changed
  SELECT
    n.asset_id, n.column_name, 'type_changed',
    o.data_type, n.data_type
  FROM new_cols n
  JOIN old_cols o USING (asset_id, column_name)
  WHERE COALESCE(n.data_type, '') != COALESCE(o.data_type, '')

  UNION ALL
  -- nullable_changed
  SELECT
    n.asset_id, n.column_name, 'nullable_changed',
    o.is_nullable, n.is_nullable
  FROM new_cols n
  JOIN old_cols o USING (asset_id, column_name)
  WHERE COALESCE(n.is_nullable, '') != COALESCE(o.is_nullable, '')

  UNION ALL
  -- description_changed
  SELECT
    n.asset_id, n.column_name, 'description_changed',
    o.description, n.description
  FROM new_cols n
  JOIN old_cols o USING (asset_id, column_name)
  WHERE COALESCE(n.description, '') != COALESCE(o.description, '')
)
SELECT
  d.asset_id,
  d.column_name,
  d.change_type,
  d.before_value,
  d.after_value,
  CAST(NULL AS STRING) AS evidence_job_id,
  CAST(NULL AS STRING) AS evidence_user,
  CAST(NULL AS STRING) AS evidence_ddl,
  CURRENT_TIMESTAMP()  AS observed_at
FROM diffs d;
