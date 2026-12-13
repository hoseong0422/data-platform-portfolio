-- catalog_assets: 일자별/시간별 샤딩 테이블을 그룹 자산으로 묶기 (Q-R Hybrid)
--
-- 휴리스틱:
--   - bq_table 중 name 이 `_YYYYMMDD`, `_YYYYMMDD_HHMM` 또는 `_YYYYMMDDHH` suffix 로 끝남
--     (예: reward_log_20260425, personal_info_hashing_targets_20260204_0240,
--          ads_hourly_backup_2026070600)
--     마지막 2자리(구분자 없는 HH)는 00~23 범위로 제한해 일반 10자리 숫자 오탐을 줄인다.
--   - 같은 (project, dataset, prefix) 면 shard 개수와 무관하게 group 인정
--     (사용자 요청 2026-04-30: 전부 그룹핑. 임계치 제거)
--   - 같은 prefix 의 다른 시간대 (`_0240`, `_0340` 등) shard 도 한 group 에 묶임
--   - group asset_id = `{project}.{dataset}.{prefix}_*`
--   - asset_type = 'bq_sharded_group'
--   - metadata: shard_pattern, shard_count, shard_first_date, shard_last_date, latest_shard_id
--   - 기존 shard 자산은 유지하고 metadata.shard_group_id 만 patch
--
-- 멱등 — assets_finalize 이후 매일 실행해도 같은 결과.
-- DAG 의존: task_finalize_assets / task_register_embulk_assets 이후.

-- ──────────────────────────────────────────────────────────────────────────
-- 0) 임시 그룹 후보 테이블 — 두 MERGE 가 동일한 정의를 공유하도록 미리 계산
-- ──────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE TEMP TABLE _shard_group_candidates AS
WITH shards AS (
  SELECT
    asset_id,
    project_or_account,
    namespace,
    name,
    REGEXP_REPLACE(name, r"_\d{8}(_\d{4}|[01]\d|2[0-3])?$", "")    AS prefix,
    REGEXP_EXTRACT(name, r"_(\d{8})(?:_\d{4}|[01]\d|2[0-3])?$")    AS shard_date
  FROM `analytics-project.data_catalog.catalog_assets`
  WHERE asset_type = 'bq_table'
    AND REGEXP_CONTAINS(name, r"_\d{8}(_\d{4}|[01]\d|2[0-3])?$")
),
grp AS (
  SELECT
    project_or_account,
    namespace,
    prefix,
    COUNT(*)              AS shard_count,
    MIN(shard_date)       AS shard_first_date,
    MAX(shard_date)       AS shard_last_date,
    ARRAY_AGG(asset_id ORDER BY shard_date DESC LIMIT 1)[OFFSET(0)] AS latest_shard_id
  FROM shards
  GROUP BY project_or_account, namespace, prefix
)
SELECT
  s.asset_id           AS shard_asset_id,
  s.project_or_account,
  s.namespace,
  s.prefix,
  s.shard_date,
  CONCAT(s.project_or_account, '.', s.namespace, '.', s.prefix, '_*') AS group_asset_id,
  g.shard_count,
  g.shard_first_date,
  g.shard_last_date,
  g.latest_shard_id
FROM shards s
JOIN grp g
  USING (project_or_account, namespace, prefix);

-- ──────────────────────────────────────────────────────────────────────────
-- 1) 그룹 자산 upsert
-- ──────────────────────────────────────────────────────────────────────────
MERGE `analytics-project.data_catalog.catalog_assets` T
USING (
  SELECT
    group_asset_id           AS asset_id,
    'bq_sharded_group'        AS asset_type,
    CONCAT(prefix, '_*')      AS display_name,
    project_or_account,
    namespace,
    CONCAT(prefix, '_*')      AS name,
    CAST(NULL AS STRING)      AS description,
    CAST(NULL AS STRING)      AS url,
    JSON_OBJECT(
      'shard_pattern',     '_YYYYMMDD(_HHMM)?',
      'shard_count',       shard_count,
      'shard_first_date',  shard_first_date,
      'shard_last_date',   shard_last_date,
      'latest_shard_id',   latest_shard_id
    ) AS metadata
  FROM _shard_group_candidates
  GROUP BY
    group_asset_id, project_or_account, namespace, prefix,
    shard_count, shard_first_date, shard_last_date, latest_shard_id
) S
ON T.asset_id = S.asset_id
WHEN MATCHED THEN UPDATE SET
  asset_type    = S.asset_type,
  display_name  = S.display_name,
  metadata      = S.metadata,
  last_seen_at  = CURRENT_TIMESTAMP()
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
    CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(), NULL
  );

-- ──────────────────────────────────────────────────────────────────────────
-- 2) 기존 shard 자산의 metadata.shard_group_id patch
--    BQ 의 UPDATE 는 SET 안에서 correlated subquery 를 허용하지 않으므로
--    JOIN 형태로 처리.
-- ──────────────────────────────────────────────────────────────────────────
UPDATE `analytics-project.data_catalog.catalog_assets` T
SET
  metadata = IF(
    T.metadata IS NULL,
    JSON_OBJECT('shard_group_id', S.group_asset_id),
    JSON_SET(T.metadata, '$.shard_group_id', S.group_asset_id)
  ),
  last_seen_at = CURRENT_TIMESTAMP()
FROM _shard_group_candidates S
WHERE T.asset_id = S.shard_asset_id
  AND (
    T.metadata IS NULL
    OR JSON_VALUE(T.metadata, '$.shard_group_id') IS DISTINCT FROM S.group_asset_id
  );
