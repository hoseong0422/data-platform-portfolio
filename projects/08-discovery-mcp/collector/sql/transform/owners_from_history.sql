-- catalog_assets.owners 채우기 — analytics-project 사용자 테이블의 owner 를 생성자 이력으로 채운다
--
-- 출처: analytics-project.data_catalog.catalog_table_owners (Z018 이 관리하는 생성자 이력. owner = BQ 라벨 값과 같은 형식,
--       생성자 이메일 @ 앞부분을 소문자화하고 . 등을 _ 로 바꾼 값. Z018 merge_owner_history.sql 참고)
-- 대상: project_or_account = 'analytics-project' 의
--   - bq_table          : 이력의 owner 그대로                       (owner_basis = table_creator)
--   - bq_sharded_group  : 지금 관측되는 샤드 중 가장 늦게 만든 샤드의 owner (owner_basis = latest_shard_creator)
-- 이력이 없거나 owner = 'unknown' 인 자산은 건드리지 않는다. 한 번 채운 owners 를 지우는 로직은 없다.
-- MCP(discovery-mcp)는 metadata.owner_basis / owner_source 를 읽어 상세 화면에 owner 기준을 보여 준다.
--
-- 이 단계는 catalog_assets.owners 의 유일한 writer 다. 다른 출처(팀 owner 등)가 owners 에 쓰기 시작하면
-- 이 단계가 이력 있는 자산을 매일 덮어쓰므로 병합 정책을 다시 설계해야 한다.
--
-- metadata 의 owner_basis / owner_source 키는 assets_finalize, asset_groups 의 MERGE 가 매일 metadata 를
-- 통째로 교체하면서 지워진다. 그래서 이 단계는 매일 대상 대부분(약 1,300행)의 키를 다시 넣는다.
-- owners 값 자체는 신규·변경분만 바뀐다. 같은 날 다시 실행하면 0행이다(멱등).
--
-- DAG: Z017 finalize_log_pipeline 뒤(catalog_assets writer 직렬 체인의 끝), prune 앞. trigger_rule 기본값 유지 —
--      all_done 으로 바꾸면 상류 실패 시 다른 catalog_assets writer 와 동시에 돌 수 있다.
--
-- 되돌리기: UPDATE catalog_assets SET owners = [], metadata = JSON_REMOVE(metadata, '$.owner_basis', '$.owner_source')
--          WHERE project_or_account = 'analytics-project' AND ARRAY_LENGTH(owners) > 0  (owners writer 가 이 단계뿐이라 범위가 정확하다)

CREATE TEMP TABLE _owner_src AS
WITH h AS (
  SELECT CONCAT(project_id, '.', dataset_id, '.', table_id) AS asset_id,
         owner, source, created_at
  FROM `analytics-project.data_catalog.catalog_table_owners`
  WHERE project_id = 'analytics-project'
    AND owner IS NOT NULL AND owner != 'unknown'
),
bq AS (
  SELECT asset_id, last_seen_at, JSON_VALUE(metadata, '$.shard_group_id') AS shard_group_id
  FROM `analytics-project.data_catalog.catalog_assets`
  WHERE project_or_account = 'analytics-project' AND asset_type = 'bq_table'
),
-- 이번 수집에서 관측된 테이블 = 가장 최근 last_seen_at 에서 12시간 이내 (삭제된 샤드 제외)
seen AS (
  SELECT TIMESTAMP_SUB(MAX(last_seen_at), INTERVAL 12 HOUR) AS since FROM bq
),
tbl AS (
  SELECT bq.asset_id, h.owner, h.source, 'table_creator' AS basis
  FROM bq JOIN h USING (asset_id)
),
grp AS (
  SELECT bq.shard_group_id AS asset_id,
         ARRAY_AGG(STRUCT(h.owner, h.source)
                   ORDER BY h.created_at DESC, bq.asset_id DESC LIMIT 1)[OFFSET(0)] AS latest
  FROM bq JOIN h USING (asset_id) CROSS JOIN seen
  WHERE bq.shard_group_id IS NOT NULL
    AND bq.last_seen_at >= seen.since
  GROUP BY 1
)
SELECT asset_id, owner, source, basis, 'bq_table' AS asset_type FROM tbl
UNION ALL
SELECT g.asset_id, g.latest.owner, g.latest.source, 'latest_shard_creator', 'bq_sharded_group'
FROM grp g
JOIN `analytics-project.data_catalog.catalog_assets` a
  ON a.asset_id = g.asset_id
 AND a.asset_type = 'bq_sharded_group'
 AND a.project_or_account = 'analytics-project';

-- 소스가 asset_id 당 1행이 아니면 UPDATE ... FROM 이 실패하므로 원인을 드러내고 먼저 멈춘다
ASSERT (SELECT COUNT(*) = COUNT(DISTINCT asset_id) FROM _owner_src)
  AS 'owners_from_history: _owner_src 에 중복 asset_id 가 있다 (이력 또는 카탈로그 중복 확인)';

UPDATE `analytics-project.data_catalog.catalog_assets` T
SET owners   = [S.owner],
    metadata = JSON_SET(COALESCE(T.metadata, JSON '{}'),
                        '$.owner_basis',  S.basis,
                        '$.owner_source', S.source)
FROM _owner_src S
WHERE T.asset_id = S.asset_id
  AND T.asset_type = S.asset_type
  AND T.project_or_account = 'analytics-project'
  AND (ARRAY_LENGTH(T.owners) != 1
    OR T.owners[SAFE_OFFSET(0)] IS DISTINCT FROM S.owner
    OR JSON_VALUE(T.metadata, '$.owner_source') IS DISTINCT FROM S.source
    OR JSON_VALUE(T.metadata, '$.owner_basis')  IS DISTINCT FROM S.basis);
