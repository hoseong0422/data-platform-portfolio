-- catalog_staging_assets: 오늘자 BQ 자산 메타 스냅샷
-- 파라미터: @snapshot_date (DATE, KST 오늘) / ${SOURCE_PROJECT} (수집 source 프로젝트 id)
-- idempotent: 같은 (snapshot_date, source_project) 재실행 시 DELETE → INSERT
--
-- ${SOURCE_PROJECT} 는 텍스트 치환(식별자), @snapshot_date 는 값 바인딩 — 표기가 다른 이유는
-- collect/CLAUDE.md 참고. SOURCE_PROJECTS 의 프로젝트마다 task 가 하나씩 생성된다.

-- DELETE 를 project_or_account 로도 좁히지 않으면 나중에 끝난 프로젝트 task 가
-- 먼저 적재된 다른 프로젝트의 같은 날짜 스냅샷을 지운다.
DELETE FROM `analytics-project.data_catalog.catalog_staging_assets`
WHERE snapshot_date = @snapshot_date
  AND project_or_account = '${SOURCE_PROJECT}';

INSERT INTO `analytics-project.data_catalog.catalog_staging_assets` (
  asset_id, asset_type, display_name, project_or_account, namespace, name,
  description, url, metadata,
  bq_creation_time, bq_last_modified,
  total_rows, total_logical_bytes,
  snapshot_date
)
WITH tables AS (
  SELECT
    CONCAT(table_catalog, '.', table_schema, '.', table_name)         AS asset_id,
    CASE table_type
      WHEN 'BASE TABLE'        THEN 'bq_table'
      WHEN 'VIEW'              THEN 'bq_view'
      WHEN 'MATERIALIZED VIEW' THEN 'bq_materialized_view'
      WHEN 'EXTERNAL'          THEN 'bq_external'
      ELSE 'bq_table'
    END                                                                AS asset_type,
    table_catalog                                                      AS project_or_account,
    table_schema                                                       AS namespace,
    table_name                                                         AS name,
    creation_time                                                      AS bq_creation_time,
    ddl                                                                AS ddl
  FROM `${SOURCE_PROJECT}.region-us`.INFORMATION_SCHEMA.TABLES
  -- 자산 아님: _ 로 시작(백업/내부) + LOAD_TEMP_ (Embulk 적재 임시) 테이블 제외
  WHERE NOT STARTS_WITH(table_name, '_')
    AND NOT STARTS_WITH(table_name, 'LOAD_TEMP_')
    -- 데이터셋 allowlist 가 있는 프로젝트만 렌더링됨 (없으면 빈 문자열)
    ${DATASET_FILTER:table_schema}
    -- 수집 대상에서 빼는 데이터셋 (DAG 의 EXCLUDED_DATASETS)
    ${DATASET_EXCLUDE:table_schema}
),
storage AS (
  SELECT
    CONCAT(project_id, '.', table_schema, '.', table_name)             AS asset_id,
    total_rows,
    total_logical_bytes,
    storage_last_modified_time                                         AS bq_last_modified
  FROM `${SOURCE_PROJECT}.region-us`.INFORMATION_SCHEMA.TABLE_STORAGE
  WHERE NOT deleted
    ${DATASET_FILTER:table_schema}
    ${DATASET_EXCLUDE:table_schema}
)
SELECT
  t.asset_id,
  t.asset_type,
  t.name                                                               AS display_name,
  t.project_or_account,
  t.namespace,
  t.name,
  CAST(NULL AS STRING)                                                 AS description,
  CONCAT(
    'https://console.cloud.google.com/bigquery?project=', t.project_or_account,
    '&ws=!1m5!1m4!4m3!1s', t.project_or_account,
    '!2s', t.namespace,
    '!3s', t.name
  )                                                                    AS url,
  TO_JSON(STRUCT(
    t.ddl                  AS bq_ddl,
    s.total_rows           AS total_rows,
    s.total_logical_bytes  AS total_logical_bytes
  ))                                                                   AS metadata,
  t.bq_creation_time,
  s.bq_last_modified,
  s.total_rows,
  s.total_logical_bytes,
  @snapshot_date                                                       AS snapshot_date
FROM tables t
LEFT JOIN storage s USING (asset_id);
