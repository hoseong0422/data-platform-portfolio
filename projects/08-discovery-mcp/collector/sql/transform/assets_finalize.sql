-- catalog_assets: 오늘자 staging을 현재 상태로 MERGE
-- 파라미터: @snapshot_date

MERGE `analytics-project.data_catalog.catalog_assets` T
USING (
  SELECT
    asset_id, asset_type, display_name,
    project_or_account, namespace, name,
    description, url, metadata,
    bq_creation_time AS first_seen_candidate,
    bq_last_modified AS last_modified_at
  FROM `analytics-project.data_catalog.catalog_staging_assets`
  WHERE snapshot_date = @snapshot_date
) S
ON T.asset_id = S.asset_id
WHEN MATCHED THEN UPDATE SET
  asset_type         = S.asset_type,
  display_name       = S.display_name,
  project_or_account = S.project_or_account,
  namespace          = S.namespace,
  name               = S.name,
  description        = COALESCE(T.description, S.description),
  url                = S.url,
  metadata           = S.metadata,
  last_seen_at       = CURRENT_TIMESTAMP(),
  last_modified_at   = S.last_modified_at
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
    COALESCE(S.first_seen_candidate, CURRENT_TIMESTAMP()),
    CURRENT_TIMESTAMP(),
    S.last_modified_at
  );
