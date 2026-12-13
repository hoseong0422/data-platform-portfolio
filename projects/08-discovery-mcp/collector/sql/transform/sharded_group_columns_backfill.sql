-- catalog_columns: bq_sharded_group 자산 컬럼 백필 (Q-Y, B2)
--
-- 배경: asset_groups.sql 가 일자 샤딩 테이블(`prefix_YYYYMMDD`)을 그룹 자산
-- (`prefix_*`, asset_type=bq_sharded_group)으로 묶지만, 그룹 자산 자체에는 컬럼이
-- 없다(개별 샤드 bq_table 만 catalog_columns 보유). 그 결과:
--   1) 카탈로그에서 샤딩 테이블 그룹의 컬럼을 조회할 수 없고,
--   2) MySQL→BQ 컬럼 lineage(build_mysql_embulk_lineage.py)가 샤딩 타겟을 매칭하지
--      못해 엣지가 누락된다.
-- → 그룹의 "대표 샤드" 컬럼을 그룹 asset_id 로 복사해 해소한다.
--
-- 대표 샤드: 그룹 멤버(metadata.$.shard_group_id = 그룹 asset_id) 중 catalog_columns
--   를 가진 가장 최근 날짜 샤드. (그룹 metadata.latest_shard_id 가 컬럼이 없을 때를
--   대비해 "컬럼 보유 최신 샤드"로 선택 — robust)
--
-- 멱등: 그룹 자산들의 기존 컬럼을 전부 삭제 후 재삽입.
-- 미복구: 그룹 내 어떤 샤드도 컬럼이 없으면(샤드 테이블 드롭/빈 스키마) 자연 제외.
--
-- DAG 의존: task_finalize_asset_groups(그룹 생성) + task_finalize_columns(샤드 컬럼) 이후.

-- 1) 그룹 자산의 기존 컬럼 선삭제 (멱등)
DELETE FROM `analytics-project.data_catalog.catalog_columns`
WHERE asset_id IN (
  SELECT asset_id FROM `analytics-project.data_catalog.catalog_assets`
  WHERE asset_type = 'bq_sharded_group'
);

-- 2) 컬럼 보유 최신 샤드 → 그룹 asset_id 로 컬럼 복사
INSERT INTO `analytics-project.data_catalog.catalog_columns` (
  asset_id, column_name, ordinal_position, data_type, is_nullable,
  is_partitioning_column, clustering_ordinal_position, description, last_seen_at
)
WITH shards_with_cols AS (
  SELECT DISTINCT asset_id FROM `analytics-project.data_catalog.catalog_columns`
),
ranked AS (
  SELECT
    JSON_VALUE(s.metadata, '$.shard_group_id')                   AS group_id,
    s.asset_id                                                   AS shard_id,
    ROW_NUMBER() OVER (
      PARTITION BY JSON_VALUE(s.metadata, '$.shard_group_id')
      ORDER BY REGEXP_EXTRACT(s.name, r'_(\d{8})(?:_\d{4})?$') DESC
    )                                                            AS rn
  FROM `analytics-project.data_catalog.catalog_assets` s
  JOIN shards_with_cols w ON w.asset_id = s.asset_id
  WHERE s.asset_type = 'bq_table'
    AND JSON_VALUE(s.metadata, '$.shard_group_id') IS NOT NULL
),
chosen AS (
  SELECT group_id, shard_id FROM ranked WHERE rn = 1
)
SELECT
  ch.group_id                    AS asset_id,
  c.column_name,
  c.ordinal_position,
  c.data_type,
  c.is_nullable,
  c.is_partitioning_column,
  c.clustering_ordinal_position,
  c.description,
  CURRENT_TIMESTAMP()            AS last_seen_at
FROM chosen ch
JOIN `analytics-project.data_catalog.catalog_columns` c
  ON c.asset_id = ch.shard_id;
