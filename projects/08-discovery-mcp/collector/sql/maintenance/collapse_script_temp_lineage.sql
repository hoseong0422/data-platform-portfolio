-- 1회성: catalog_lineage 에 이미 쌓인 BQ 스크립트 임시 테이블(`<project>._script<hash>.<name>`) 엣지를
-- transform/lineage.sql 과 같은 규칙으로 접는다(`A → tmp → … → B` ⇒ `A → B`) 그리고 임시 노드 엣지를 지운다.
--
-- 왜 audit 를 다시 읽지 않고 catalog_lineage 자체를 접나: catalog_audit_jobs 는 2026-08-05 이후만 남아 있는데
-- 임시 노드 엣지는 2026-06-30 부터 있다. 엣지 테이블만으로도 같은 결과를 만들 수 있다.
--
-- 실행 순서: transform/lineage.sql 수정본이 배포된 뒤 수동 1회 실행. 배포 전에 돌리면 그 다음 일일 실행이
-- 그날치 임시 노드 엣지를 다시 넣는다(과거 일자는 다시 안 건드리므로 그날치만 남는다).
-- 재실행해도 안전하다 — 임시 노드 엣지가 이미 없으면 INSERT 0 / DELETE 0.

BEGIN TRANSACTION;

CREATE TEMP TABLE collapsed AS
WITH RECURSIVE
tmp_edges AS (
  SELECT
    src_asset_id,
    dst_asset_id,
    REGEXP_CONTAINS(src_asset_id, r'^[^.]+\._script[0-9a-f]+\.') AS src_is_tmp,
    REGEXP_CONTAINS(dst_asset_id, r'^[^.]+\._script[0-9a-f]+\.') AS dst_is_tmp,
    statement_type,
    user_email,
    evidence_job_id,
    observed_at
  FROM `analytics-project.data_catalog.catalog_lineage`
  WHERE relation = 'bq_query'
    AND (
      REGEXP_CONTAINS(src_asset_id, r'^[^.]+\._script[0-9a-f]+\.')
      OR REGEXP_CONTAINS(dst_asset_id, r'^[^.]+\._script[0-9a-f]+\.')
    )
),
tmp_origin AS (
  SELECT dst_asset_id AS tmp_asset_id, src_asset_id AS origin_asset_id, 1 AS hops
  FROM tmp_edges
  WHERE dst_is_tmp AND NOT src_is_tmp
  UNION ALL
  SELECT e.dst_asset_id, t.origin_asset_id, t.hops + 1
  FROM tmp_origin AS t
  JOIN tmp_edges AS e
    ON e.src_asset_id = t.tmp_asset_id
  WHERE e.src_is_tmp AND e.dst_is_tmp
    AND t.hops < 10
)
SELECT DISTINCT
  o.origin_asset_id      AS src_asset_id,
  e.dst_asset_id,
  'bq_query'             AS relation,
  e.statement_type,
  e.user_email,
  e.evidence_job_id,
  CAST(NULL AS STRING)   AS evidence_path,
  e.observed_at
FROM tmp_edges AS e
JOIN (SELECT DISTINCT tmp_asset_id, origin_asset_id FROM tmp_origin) AS o
  ON e.src_asset_id = o.tmp_asset_id
WHERE e.src_is_tmp AND NOT e.dst_is_tmp
  AND o.origin_asset_id != e.dst_asset_id;

INSERT INTO `analytics-project.data_catalog.catalog_lineage` (
  src_asset_id, dst_asset_id, relation,
  statement_type, user_email,
  evidence_job_id, evidence_path, observed_at
)
SELECT
  src_asset_id, dst_asset_id, relation,
  statement_type, user_email,
  evidence_job_id, evidence_path, observed_at
FROM collapsed;

DELETE FROM `analytics-project.data_catalog.catalog_lineage`
WHERE relation = 'bq_query'
  AND (
    REGEXP_CONTAINS(src_asset_id, r'^[^.]+\._script[0-9a-f]+\.')
    OR REGEXP_CONTAINS(dst_asset_id, r'^[^.]+\._script[0-9a-f]+\.')
  );

COMMIT TRANSACTION;
