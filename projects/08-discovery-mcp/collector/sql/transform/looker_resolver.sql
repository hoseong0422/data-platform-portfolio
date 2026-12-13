-- catalog_looker_resources: BQ audit log에서 Looker Studio 리소스 식별 + 누적
-- 휴리스틱: query_excerpt에서 datasourceId/reportId UUID 추출
--           Looker Studio 자동 주석(/* Looker Studio */)도 식별 보조
-- 파라미터: @target_date (KST 전일)
-- 동작: 후보 추출 → MERGE (기존 행에는 last_seen_at 갱신 + user_email 누적)
-- Q-E: seen_user_emails ARRAY 누적

CREATE TEMP TABLE looker_candidates AS
WITH base AS (
  SELECT
    job_id,
    user_email,
    creation_time,
    destination_table,
    REGEXP_EXTRACT(query_excerpt,
      r'(?i)datasource[_-]?id["\']?\s*[:=]\s*["\']?([a-f0-9\-]{36})')   AS datasource_id,
    REGEXP_EXTRACT(query_excerpt,
      r'(?i)report[_-]?id["\']?\s*[:=]\s*["\']?([a-f0-9\-]{36})')       AS report_id,
    REGEXP_CONTAINS(query_excerpt, r'(?i)Looker\s*Studio')              AS has_looker_marker
  FROM `analytics-project.data_catalog.catalog_audit_jobs`
  WHERE DATE(creation_time, 'Asia/Seoul') = @target_date
    AND statement_type = 'SELECT'
    AND query_excerpt IS NOT NULL
),
flat AS (
  -- datasource
  SELECT 'datasource' AS type, datasource_id AS id,
         user_email, creation_time,
         destination_table
  FROM base
  WHERE datasource_id IS NOT NULL

  UNION ALL
  -- report
  SELECT 'report' AS type, report_id AS id,
         user_email, creation_time,
         destination_table
  FROM base
  WHERE report_id IS NOT NULL
)
SELECT
  type,
  id,
  -- destination이 있으면 BQ asset_id 형태로 모음 (related_bq_assets 갱신용)
  ARRAY_AGG(DISTINCT
    CASE
      WHEN destination_table.table_id IS NOT NULL
      THEN CONCAT(destination_table.project_id, '.', destination_table.dataset_id, '.', destination_table.table_id)
      ELSE NULL
    END IGNORE NULLS
  )                                          AS related_bq_assets,
  ARRAY_AGG(DISTINCT user_email IGNORE NULLS) AS new_user_emails,
  MIN(creation_time)                         AS min_creation_time,
  MAX(creation_time)                         AS max_creation_time
FROM flat
GROUP BY type, id;

-- BQ MERGE의 UPDATE 절에서는 T.*를 참조하는 correlated subquery 미지원.
-- 미리 기존 행과 LEFT JOIN해서 합쳐진 배열을 TEMP 테이블에 산출 후 단순 컬럼 대입.
CREATE TEMP TABLE looker_merged AS
SELECT
  c.type,
  c.id,
  c.min_creation_time,
  c.max_creation_time,
  c.new_user_emails,
  c.related_bq_assets,
  GREATEST(
    IFNULL(t.last_seen_at, TIMESTAMP('1970-01-01')),
    c.max_creation_time
  )                                                                       AS last_seen_at_merged,
  ARRAY(
    SELECT DISTINCT email
    FROM UNNEST(ARRAY_CONCAT(IFNULL(t.seen_user_emails, []), IFNULL(c.new_user_emails, []))) AS email
    WHERE email IS NOT NULL
  )                                                                       AS seen_user_emails_merged,
  ARRAY(
    SELECT DISTINCT asset
    FROM UNNEST(ARRAY_CONCAT(IFNULL(t.related_bq_assets, []), IFNULL(c.related_bq_assets, []))) AS asset
    WHERE asset IS NOT NULL
  )                                                                       AS related_bq_assets_merged
FROM looker_candidates c
LEFT JOIN `analytics-project.data_catalog.catalog_looker_resources` t
  ON t.type = c.type AND t.id = c.id;

-- MERGE: id별로 누적
MERGE `analytics-project.data_catalog.catalog_looker_resources` T
USING looker_merged S
ON T.type = S.type AND T.id = S.id
WHEN MATCHED THEN UPDATE SET
  last_seen_at      = S.last_seen_at_merged,
  seen_user_emails  = S.seen_user_emails_merged,
  related_bq_assets = S.related_bq_assets_merged
WHEN NOT MATCHED THEN
  INSERT (type, id, display_name, url, first_seen_at, last_seen_at, seen_user_emails, related_bq_assets)
  VALUES (
    S.type,
    S.id,
    NULL,                                                               -- display_name 알 수 없음 (UI에서 id로 fallback)
    CASE S.type
      WHEN 'report'     THEN CONCAT('https://lookerstudio.google.com/reporting/', S.id)
      WHEN 'datasource' THEN CONCAT('https://lookerstudio.google.com/datasources/', S.id)
      ELSE NULL
    END,
    S.min_creation_time,
    S.max_creation_time,
    S.new_user_emails,
    S.related_bq_assets
  );

-- catalog_assets에도 looker_report / looker_datasource 등록 (asset_id 규칙 Q-I)
MERGE `analytics-project.data_catalog.catalog_assets` T
USING (
  SELECT
    CONCAT('lookerstudio:', type, ':', id)                               AS asset_id,
    CASE type WHEN 'report' THEN 'looker_report' ELSE 'looker_datasource' END AS asset_type,
    id                                                                   AS display_name,
    'lookerstudio'                                                       AS project_or_account,
    type                                                                 AS namespace,
    id                                                                   AS name,
    CASE type
      WHEN 'report'     THEN CONCAT('https://lookerstudio.google.com/reporting/', id)
      WHEN 'datasource' THEN CONCAT('https://lookerstudio.google.com/datasources/', id)
    END                                                                  AS url,
    TO_JSON(STRUCT(seen_user_emails AS seen_user_emails,
                   related_bq_assets AS related_bq_assets))               AS metadata,
    first_seen_at,
    last_seen_at
  FROM `analytics-project.data_catalog.catalog_looker_resources`
) S
ON T.asset_id = S.asset_id
WHEN MATCHED THEN UPDATE SET
  asset_type   = S.asset_type,
  display_name = COALESCE(T.display_name, S.display_name),
  metadata     = S.metadata,
  url          = S.url,
  last_seen_at = S.last_seen_at
WHEN NOT MATCHED THEN
  INSERT (asset_id, asset_type, display_name, project_or_account, namespace, name,
          owners, tags, description, url, metadata,
          first_seen_at, last_seen_at, last_modified_at)
  VALUES (S.asset_id, S.asset_type, S.display_name, S.project_or_account, S.namespace, S.name,
          NULL, NULL, NULL, S.url, S.metadata,
          S.first_seen_at, S.last_seen_at, S.last_seen_at);

-- looker → BQ 관계를 lineage로 저장 (relation='looker_query')
INSERT INTO `analytics-project.data_catalog.catalog_lineage` (
  src_asset_id, dst_asset_id, relation,
  statement_type, user_email,
  evidence_job_id, evidence_path, observed_at
)
SELECT
  CONCAT('lookerstudio:', type, ':', id)                                 AS src_asset_id,
  bq_asset                                                                AS dst_asset_id,
  'looker_query'                                                          AS relation,
  'SELECT'                                                                AS statement_type,
  CAST(NULL AS STRING)                                                    AS user_email,
  CAST(NULL AS STRING)                                                    AS evidence_job_id,
  CAST(NULL AS STRING)                                                    AS evidence_path,
  CURRENT_TIMESTAMP()                                                     AS observed_at
FROM `analytics-project.data_catalog.catalog_looker_resources`,
     UNNEST(IFNULL(related_bq_assets, [])) AS bq_asset
WHERE bq_asset IS NOT NULL;
