-- catalog_columns_history: Q-Q B+D 하이브리드
-- B: 오늘자 staging vs 어제 상태(catalog_columns) 비교 → 7종 변경 분류
-- D: 어제~오늘 DDL audit job을 dst_asset_id로 매칭하여 evidence 보강 (없으면 NULL)
-- 파라미터: @snapshot_date (DATE, KST 오늘)

INSERT INTO `analytics-project.data_catalog.catalog_columns_history` (
  asset_id, column_name, change_type,
  before_value, after_value,
  evidence_job_id, evidence_user, evidence_ddl,
  observed_at
)
WITH new_cols AS (
  SELECT
    asset_id, column_name, ordinal_position,
    data_type, is_nullable,
    is_partitioning_column, clustering_ordinal_position,
    description
  FROM `analytics-project.data_catalog.catalog_staging_columns`
  WHERE snapshot_date = @snapshot_date
),
old_cols_exact AS (
  SELECT
    asset_id, column_name, ordinal_position,
    data_type, is_nullable,
    is_partitioning_column, clustering_ordinal_position,
    description
  FROM `analytics-project.data_catalog.catalog_columns`
),
-- 샤딩 테이블(`_YYYYMMDD`/`_YYYYMMDD_HHMM`/`_YYYYMMDDHH`)은 매일(또는 매시간) 새
-- asset_id 가 생겨 old_cols_exact 에 이력이 없다. 그대로 두면 신규 샤드가 생성될
-- 때마다 전체 컬럼이 column_added 로 오탐된다(예: ad_daily_reports_20260705 전체
-- 컬럼 6398건). 같은 prefix 그룹에서 이미 추적 중이던 가장 최근 샤드의 컬럼을
-- baseline 으로 리매핑해, 실제 스키마 변경만 남긴다. asset_groups.sql 의 샤드
-- 정규식과 동일하게 유지 — 한쪽만 고치지 말 것.
shard_new AS (
  SELECT DISTINCT
    n.asset_id,
    REGEXP_REPLACE(n.asset_id, r'_\d{8}(_\d{4}|[01]\d|2[0-3])?$', '') AS prefix
  FROM new_cols n
  WHERE REGEXP_CONTAINS(n.asset_id, r'_\d{8}(_\d{4}|[01]\d|2[0-3])?$')
    AND NOT EXISTS (
      SELECT 1 FROM old_cols_exact o WHERE o.asset_id = n.asset_id
    )
),
shard_old_prefix AS (
  SELECT DISTINCT
    asset_id,
    REGEXP_REPLACE(asset_id, r'_\d{8}(_\d{4}|[01]\d|2[0-3])?$', '') AS prefix
  FROM old_cols_exact
  WHERE REGEXP_CONTAINS(asset_id, r'_\d{8}(_\d{4}|[01]\d|2[0-3])?$')
),
shard_baseline AS (
  SELECT
    sn.asset_id AS shard_asset_id,
    ARRAY_AGG(sop.asset_id ORDER BY sop.asset_id DESC LIMIT 1)[OFFSET(0)] AS baseline_asset_id
  FROM shard_new sn
  JOIN shard_old_prefix sop ON sop.prefix = sn.prefix
  GROUP BY sn.asset_id
),
shard_baseline_cols AS (
  SELECT
    sb.shard_asset_id AS asset_id,
    oc.column_name, oc.ordinal_position,
    oc.data_type, oc.is_nullable,
    oc.is_partitioning_column, oc.clustering_ordinal_position,
    oc.description
  FROM shard_baseline sb
  JOIN old_cols_exact oc ON oc.asset_id = sb.baseline_asset_id
),
old_cols AS (
  SELECT * FROM old_cols_exact
  UNION ALL
  SELECT * FROM shard_baseline_cols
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
  -- column_removed
  -- new_cols 는 BQ staging(catalog_staging_columns) 만 담기므로, old_cols(catalog_columns,
  -- BQ+MySQL+Looker 전부)를 그대로 비교하면 MySQL/Looker 자산 컬럼이 매일 column_removed 로
  -- 오탐된다(이들은 BQ staging 에 구조적으로 존재할 수 없음). 따라서 "자산 자체가 이번
  -- 스냅샷에 여전히 존재"(= BQ 테이블)할 때만 컬럼 단위 삭제로 기록한다. 자산 전체가 사라진
  -- 경우는 컬럼이 아니라 자산 단위 삭제이므로 여기서 제외.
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
  WHERE n.data_type != o.data_type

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

  UNION ALL
  -- partition_changed
  SELECT
    n.asset_id, n.column_name, 'partition_changed',
    CAST(o.is_partitioning_column AS STRING),
    CAST(n.is_partitioning_column AS STRING)
  FROM new_cols n
  JOIN old_cols o USING (asset_id, column_name)
  WHERE COALESCE(n.is_partitioning_column, FALSE) != COALESCE(o.is_partitioning_column, FALSE)

  UNION ALL
  -- clustering_changed
  SELECT
    n.asset_id, n.column_name, 'clustering_changed',
    CAST(o.clustering_ordinal_position AS STRING),
    CAST(n.clustering_ordinal_position AS STRING)
  FROM new_cols n
  JOIN old_cols o USING (asset_id, column_name)
  WHERE COALESCE(n.clustering_ordinal_position, -1) != COALESCE(o.clustering_ordinal_position, -1)
),
ddl_evidence AS (
  -- D: 어제~오늘 사이 DDL audit. dst asset_id별 가장 최근 1건 매칭.
  SELECT
    asset_id, job_id, user_email, query_excerpt,
    ROW_NUMBER() OVER (PARTITION BY asset_id ORDER BY creation_time DESC) AS rn
  FROM (
    SELECT
      CONCAT(destination_table.project_id, '.', destination_table.dataset_id, '.', destination_table.table_id) AS asset_id,
      job_id, user_email, query_excerpt, creation_time
    FROM `analytics-project.data_catalog.catalog_audit_jobs`
    WHERE DATE(creation_time, 'Asia/Seoul') BETWEEN DATE_SUB(@snapshot_date, INTERVAL 1 DAY) AND @snapshot_date
      AND statement_type IN (
        'CREATE_TABLE', 'CREATE_TABLE_AS_SELECT',
        'CREATE_OR_REPLACE_TABLE', 'CREATE_VIEW',
        'CREATE_OR_REPLACE_VIEW', 'CREATE_MATERIALIZED_VIEW',
        'ALTER_TABLE'
      )
      AND destination_table.table_id IS NOT NULL
  )
)
SELECT
  d.asset_id,
  d.column_name,
  d.change_type,
  d.before_value,
  d.after_value,
  evt.job_id        AS evidence_job_id,
  evt.user_email    AS evidence_user,
  evt.query_excerpt AS evidence_ddl,
  CURRENT_TIMESTAMP() AS observed_at
FROM diffs d
LEFT JOIN ddl_evidence evt
  ON  d.asset_id = evt.asset_id
  AND evt.rn = 1;
