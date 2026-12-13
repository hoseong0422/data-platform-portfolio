-- catalog_embulk_configs: 오늘자 staging을 현재 상태로 MERGE
-- 파라미터: @snapshot_date
-- 키: (config_path, source_table, target_table)  ※ 1 yml에 여러 task, 같은 source가 다른 target으로 갈 수 있음
--
-- 2단계: (1) 오늘자 staging에 있는 config_path 범위에서 사라진 task 사전 DELETE
--        (2) staging → catalog_embulk_configs MERGE (UPSERT only)
-- 이유: BQ MERGE의 WHEN NOT MATCHED BY SOURCE 절은 correlated subquery 미지원.

DELETE FROM `analytics-project.data_catalog.catalog_embulk_configs` T
WHERE T.config_path IN (
  SELECT DISTINCT config_path
  FROM `analytics-project.data_catalog.catalog_staging_embulk_configs`
  WHERE snapshot_date = @snapshot_date
)
AND NOT EXISTS (
  SELECT 1
  FROM `analytics-project.data_catalog.catalog_staging_embulk_configs` S
  WHERE S.snapshot_date = @snapshot_date
    AND S.config_path   = T.config_path
    AND S.source_table  = T.source_table
    AND S.target_table  = T.target_table
);

MERGE `analytics-project.data_catalog.catalog_embulk_configs` T
USING (
  SELECT
    config_path, dag_id, service_code, schedule_kind,
    source_secret_name, source_db_alias,
    source_table,
    target_project, target_dataset, target_table,
    full_scan, single_table, mode, partitioning, custom_query,
    yaml_hash,
    CURRENT_TIMESTAMP() AS parsed_at
  FROM `analytics-project.data_catalog.catalog_staging_embulk_configs`
  WHERE snapshot_date = @snapshot_date
) S
ON  T.config_path   = S.config_path
AND T.source_table  = S.source_table
AND T.target_table  = S.target_table
WHEN MATCHED THEN UPDATE SET
  dag_id              = S.dag_id,
  service_code        = S.service_code,
  schedule_kind       = S.schedule_kind,
  source_secret_name  = S.source_secret_name,
  source_db_alias     = S.source_db_alias,
  target_project      = S.target_project,
  target_dataset      = S.target_dataset,
  full_scan           = S.full_scan,
  single_table        = S.single_table,
  mode                = S.mode,
  partitioning        = S.partitioning,
  custom_query        = S.custom_query,
  yaml_hash           = S.yaml_hash,
  parsed_at           = S.parsed_at
WHEN NOT MATCHED THEN
  INSERT (
    config_path, dag_id, service_code, schedule_kind,
    source_secret_name, source_db_alias,
    source_table, target_project, target_dataset, target_table,
    full_scan, single_table, mode, partitioning, custom_query,
    yaml_hash, parsed_at
  )
  VALUES (
    S.config_path, S.dag_id, S.service_code, S.schedule_kind,
    S.source_secret_name, S.source_db_alias,
    S.source_table, S.target_project, S.target_dataset, S.target_table,
    S.full_scan, S.single_table, S.mode, S.partitioning, S.custom_query,
    S.yaml_hash, S.parsed_at
  );
