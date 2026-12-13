-- 로그 파이프라인 staging(오늘 KST 스냅샷) → catalog_assets / catalog_lineage
-- 입력: catalog_staging_log_pipeline_{assets,edges} (scripts/collect_log_pipeline.py)
-- 3단: ① 자산 MERGE ② 오늘자 엣지 교체 ③ 오래 안 보인 자산 정리
--
-- 이 파이프라인이 만드는 자산 타입(app_service / app_container / kafka_topic / gcs_path / es_index)은 이 SQL 만
-- 쓴다. BigQuery 자산은 만들지 않는다 — 엣지의 dst 로만 참조하고 소유는 BQ 수집(assets_finalize)이다.
-- metadata 는 다른 소스와 섞이지 않게 $.log_pipeline 아래에 둔다.

-- ① 자산 ──────────────────────────────────────────────────────────────
MERGE `analytics-project.data_catalog.catalog_assets` T
USING (
  SELECT asset_id, asset_type, display_name, project_or_account, namespace, name, url,
         JSON_OBJECT('log_pipeline', metadata) AS metadata
  FROM `analytics-project.data_catalog.catalog_staging_log_pipeline_assets`
  WHERE snapshot_date = @snapshot_date
) S
ON T.asset_id = S.asset_id
WHEN MATCHED THEN UPDATE SET
  asset_type         = S.asset_type,
  display_name       = S.display_name,
  project_or_account = S.project_or_account,
  namespace          = S.namespace,
  name               = S.name,
  url                = S.url,
  metadata           = S.metadata,
  last_seen_at       = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN
  INSERT (asset_id, asset_type, display_name, project_or_account, namespace, name,
          owners, tags, description, url, metadata, first_seen_at, last_seen_at, last_modified_at)
  VALUES (S.asset_id, S.asset_type, S.display_name, S.project_or_account, S.namespace, S.name,
          NULL, NULL, CAST(NULL AS STRING), S.url, S.metadata, CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(),
          CAST(NULL AS TIMESTAMP));

-- ② 엣지 ──────────────────────────────────────────────────────────────
-- catalog_lineage 는 append-only 시계열이지만, 같은 날 재실행 시 중복이 쌓이지 않도록
-- 이 파이프라인 relation 의 오늘자 행만 지우고 다시 넣는다.
DELETE FROM `analytics-project.data_catalog.catalog_lineage`
WHERE relation IN ('service_owns', 'kafka_produce', 'logstash', 'kafka_connect', 'log_load')
  AND DATE(observed_at, 'Asia/Seoul') = @snapshot_date;

INSERT INTO `analytics-project.data_catalog.catalog_lineage` (
  src_asset_id, dst_asset_id, relation, statement_type, user_email,
  evidence_job_id, evidence_path, observed_at
)
SELECT DISTINCT
  src_asset_id, dst_asset_id, relation, statement_type, user_email,
  evidence_job_id, evidence_path, CURRENT_TIMESTAMP()
FROM `analytics-project.data_catalog.catalog_staging_log_pipeline_edges`
WHERE snapshot_date = @snapshot_date;

-- ③ 정리 ──────────────────────────────────────────────────────────────
-- 매일 전체 스냅샷을 다시 만들기 때문에, 7일 넘게 어떤 설정에도 안 나온 자산은 사라진 것이다
-- (토픽 폐기·파이프라인 제거·서버 폐기·컨테이너 폐기). assets_finalize 처럼 UPSERT 만 하면 유령 자산이 영구히 남는다.
-- 7일 유예는 VM cron·Connect 일시 장애로 하루 이틀 안 보인 자산을 지우지 않기 위함이다.
DELETE FROM `analytics-project.data_catalog.catalog_assets`
WHERE asset_type IN ('kafka_topic', 'gcs_path', 'es_index', 'app_service', 'app_container')
  AND JSON_VALUE(metadata, '$.log_pipeline.discovered_by') = 'log_pipeline'
  AND last_seen_at < TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY);
