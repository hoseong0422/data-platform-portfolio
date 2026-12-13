-- catalog_assets: Embulk 기반 자산 등록
--   1) embulk_job 자산 (1 DAG = 1 자산)
--   2) mysql_table 자산 (db_alias 매핑된 source_table 단위)
--
-- mysql_table asset_id 형식 (Q-I 단순화): mysql:{db_alias}.{source_table}
-- (DESIGN 원안은 mysql:{db_alias}.{database}.{table} 였으나 yaml에 database 없음)
--
-- mysql_table 자산 소유권 (Q-Y, B1): mysql_table 자산은 MySQL 스키마 직접수집
-- (mysql_assets_finalize.sql)이 단독으로 생성·소유한다. embulk 는 이미 존재하는
-- (= MySQL 이 수집한) 자산에 자기 메타만 '$.embulk' 하위로 병합할 뿐, 신규 자산을
-- 생성하지 않는다 (WHEN NOT MATCHED 없음). 이유:
--   - embulk source_table 에는 custom_query 가상 테이블명(advertisements_append,
--     ads_hourly 등)이 섞여 있어 INSERT 하면 실재하지 않는 phantom 자산이 생긴다.
--   - 실제 소스 테이블(custom_query 의 FROM 대상)은 mysql_embulk 컬럼 lineage
--     (build_mysql_embulk_lineage.py)가 sqlglot 로 해석해 연결한다.
--   - 식별 필드(asset_type/display_name/namespace/description/last_modified_at)는
--     실제 스키마를 아는 MySQL 이 소유 → embulk MATCHED 는 건드리지 않는다.
-- (embulk_job 자산은 단일 소스라 소유권 이슈 없음 — 기존 방식 유지)

-- ───────────────────────────────────────────────────────────────────────
-- 1) embulk_job
-- ───────────────────────────────────────────────────────────────────────
MERGE `analytics-project.data_catalog.catalog_assets` T
USING (
  SELECT
    CONCAT('embulk:', dag_id)                        AS asset_id,
    'embulk_job'                                     AS asset_type,
    dag_id                                           AS display_name,
    'airflow'                                        AS project_or_account,
    'airflow-dags'                                   AS namespace,
    dag_id                                           AS name,
    CAST(NULL AS STRING)                             AS description,
    CAST(NULL AS STRING)                             AS url,
    TO_JSON(STRUCT(
      ANY_VALUE(service_code)        AS service_code,
      ANY_VALUE(schedule_kind)       AS schedule_kind,
      ANY_VALUE(source_db_alias)     AS source_db_alias,
      ANY_VALUE(source_secret_name)  AS source_secret_name,
      COUNT(*)                       AS task_count,
      ARRAY_AGG(DISTINCT target_dataset IGNORE NULLS) AS target_datasets
    ))                                                AS metadata
  FROM `analytics-project.data_catalog.catalog_embulk_configs`
  WHERE dag_id IS NOT NULL
  GROUP BY dag_id
) S
ON T.asset_id = S.asset_id
WHEN MATCHED THEN UPDATE SET
  asset_type         = S.asset_type,
  display_name       = S.display_name,
  project_or_account = S.project_or_account,
  namespace          = S.namespace,
  name               = S.name,
  metadata           = S.metadata,
  last_seen_at       = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN
  INSERT (
    asset_id, asset_type, display_name,
    project_or_account, namespace, name,
    owners, tags, description, url, metadata,
    first_seen_at, last_seen_at, last_modified_at
  )
  VALUES (
    S.asset_id, S.asset_type, S.display_name,
    S.project_or_account, S.namespace, S.name,
    NULL, NULL, S.description, S.url, S.metadata,
    CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP()
  );

-- ───────────────────────────────────────────────────────────────────────
-- 2) mysql_table
-- ───────────────────────────────────────────────────────────────────────
MERGE `analytics-project.data_catalog.catalog_assets` T
USING (
  SELECT
    CONCAT('mysql:', source_db_alias, '.', source_table)  AS asset_id,
    -- MATCHED 전용이라 식별 필드는 불필요 — embulk 메타만 집계
    TO_JSON(STRUCT(
      ANY_VALUE(source_secret_name)                            AS source_secret_name,
      ARRAY_AGG(DISTINCT dag_id IGNORE NULLS)                  AS embulk_dag_ids,
      ARRAY_AGG(DISTINCT
        CONCAT(target_project, '.', target_dataset, '.', target_table)
        IGNORE NULLS
      )                                                        AS bq_targets
    ))                                                     AS metadata
  FROM `analytics-project.data_catalog.catalog_embulk_configs`
  WHERE source_db_alias IS NOT NULL
    AND source_table IS NOT NULL
  GROUP BY source_db_alias, source_table
) S
ON T.asset_id = S.asset_id
-- MATCHED 만: MySQL 직접수집이 만든 기존 자산에 embulk 메타('$.embulk')만 병합.
-- 식별 필드는 MySQL 소유라 갱신하지 않는다. WHEN NOT MATCHED 없음 → phantom 미생성.
WHEN MATCHED THEN UPDATE SET
  metadata     = JSON_SET(COALESCE(T.metadata, JSON '{}'), '$.embulk', S.metadata),
  last_seen_at = CURRENT_TIMESTAMP();
