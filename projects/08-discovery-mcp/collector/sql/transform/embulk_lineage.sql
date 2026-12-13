-- catalog_lineage: Embulk 기반 (mysql_table → bq_table)
-- relation = 'embulk'
-- evidence_path = config_path (yaml 경로)
-- v1: 컬럼 단위 매핑은 yaml에 없어 미적재 (custom_query는 C3 sqlglot 단계에서)
--
-- idempotent: 같은 (src, dst, evidence_path) 조합이 매일 들어오므로
--             append + dedup view 패턴. 여기서는 단순 INSERT로 두고
--             catalog_lineage 자체에 dedup 의미를 두지 않음 (시계열 evidence).

INSERT INTO `analytics-project.data_catalog.catalog_lineage` (
  src_asset_id, dst_asset_id, relation,
  statement_type, user_email,
  evidence_job_id, evidence_path, observed_at
)
SELECT
  CONCAT('mysql:', source_db_alias, '.', source_table)                          AS src_asset_id,
  CONCAT(target_project, '.', target_dataset, '.', target_table)                AS dst_asset_id,
  'embulk'                                                                       AS relation,
  CASE UPPER(IFNULL(mode, 'REPLACE'))
    WHEN 'APPEND'  THEN 'EMBULK_APPEND'
    WHEN 'REPLACE' THEN 'EMBULK_REPLACE'
    ELSE                'EMBULK_LOAD'
  END                                                                            AS statement_type,
  CAST(NULL AS STRING)                                                           AS user_email,
  CAST(NULL AS STRING)                                                           AS evidence_job_id,
  config_path                                                                    AS evidence_path,
  CURRENT_TIMESTAMP()                                                            AS observed_at
FROM `analytics-project.data_catalog.catalog_embulk_configs`
WHERE source_db_alias IS NOT NULL  -- secret 매핑 안 된 DAG는 lineage 생성 안 함
  AND source_table IS NOT NULL;
