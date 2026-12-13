-- catalog_lineage: 전일 audit job에서 테이블 단위 엣지 추출
-- src = referenced_tables, dst = destination_table
-- relation = 'bq_query'
-- statement_type 은 mutation (테이블/뷰 생성·갱신) 만 적재.
-- SELECT-only query 는 anonymous temp dst 가 자동 생성되어 노드 폭발의 주범 → 제외.
-- SELECT 의 사용자 추적은 catalog_audit_jobs + discovery.who_uses 에서 처리.
-- 파라미터: @target_date
-- idempotent: 같은 @target_date 재실행/backfill 시 중복 엣지 방지.
--   relation='bq_query' 의 해당 일자분만 DELETE 후 INSERT (다른 relation/일자는 미접촉).
--
-- BQ 스크립트 임시 테이블(`<project>._script<hash>.<name>`) 은 노드로 남기지 않고 건너 이어 붙인다.
--   멀티 스테이트먼트 스크립트의 CREATE TEMP TABLE 은 실행마다 새 `_script<hash>` 데이터셋에
--   만들어진다. 그대로 적재하면 매 실행이 새 노드가 되어(예: 매시 도는 service-f 적재가 하루 24개)
--   한 자산에 임시 노드 수백 개가 붙고 MCP 리니지가 노드 상한에 걸린다.
--   `A → tmp1 → tmp2 → B` 는 `A → B` 하나로 접는다(여러 단계 재귀). 접은 엣지의
--   statement_type/user/job/observed_at 은 마지막 단계(tmp → B) job 의 값이다.
--   임시 테이블의 원천(A → tmp) job 은 전일 자정을 걸쳐 실행될 수 있어 하루 앞까지 본다.
--   원천이 없거나(리터럴로 만든 임시 테이블) 비임시 테이블로 나가지 않는 임시 테이블은 엣지를 남기지 않는다.

DELETE FROM `analytics-project.data_catalog.catalog_lineage`
WHERE relation = 'bq_query'
  AND DATE(observed_at, 'Asia/Seoul') = @target_date;

INSERT INTO `analytics-project.data_catalog.catalog_lineage` (
  src_asset_id, dst_asset_id, relation,
  statement_type, user_email,
  evidence_job_id, evidence_path, observed_at
)
WITH RECURSIVE
raw_edges AS (
  SELECT
    CONCAT(ref.project_id, '.', ref.dataset_id, '.', ref.table_id) AS src_asset_id,
    CONCAT(dst.project_id, '.', dst.dataset_id, '.', dst.table_id) AS dst_asset_id,
    STARTS_WITH(ref.dataset_id, '_script')                         AS src_is_tmp,
    STARTS_WITH(dst.dataset_id, '_script')                         AS dst_is_tmp,
    statement_type,
    user_email,
    job_id,
    creation_time
  FROM `analytics-project.data_catalog.catalog_audit_jobs`,
       UNNEST(referenced_tables) AS ref
  CROSS JOIN UNNEST([destination_table]) AS dst
  WHERE DATE(creation_time, 'Asia/Seoul') BETWEEN DATE_SUB(@target_date, INTERVAL 1 DAY) AND @target_date
    AND dst.table_id IS NOT NULL
    AND ref.table_id IS NOT NULL
    -- mutation statement 만. 'SCHEDULED_QUERY' 는 audit 유령값이라 제거 — 예약쿼리의
    -- SELECT-into-destination lineage 는 scheduled_query_assets.sql(③)이 별도 보강한다.
    AND statement_type IN (
      'INSERT', 'UPDATE', 'MERGE',
      'CREATE_TABLE', 'CREATE_TABLE_AS_SELECT',
      'CREATE_OR_REPLACE_TABLE',
      'CREATE_VIEW', 'CREATE_OR_REPLACE_VIEW',
      'CREATE_MATERIALIZED_VIEW'
    )
    -- 자기 자신 참조 제외 (MERGE 등)
    AND NOT (
      ref.project_id = dst.project_id AND
      ref.dataset_id = dst.dataset_id AND
      ref.table_id   = dst.table_id
    )
),
-- 임시 테이블 → 그 임시 테이블을 만든 비임시 원천(재귀로 임시→임시 단계를 거슬러 올라간다).
tmp_origin AS (
  SELECT dst_asset_id AS tmp_asset_id, src_asset_id AS origin_asset_id, 1 AS hops
  FROM raw_edges
  WHERE dst_is_tmp AND NOT src_is_tmp
  UNION ALL
  SELECT e.dst_asset_id, t.origin_asset_id, t.hops + 1
  FROM tmp_origin AS t
  JOIN raw_edges AS e
    ON e.src_asset_id = t.tmp_asset_id
  WHERE e.src_is_tmp AND e.dst_is_tmp
    AND t.hops < 10
),
resolved AS (
  -- 비임시 → 비임시: 그대로
  SELECT src_asset_id, dst_asset_id, statement_type, user_email, job_id, creation_time
  FROM raw_edges
  WHERE NOT src_is_tmp AND NOT dst_is_tmp
  UNION ALL
  -- 임시 → 비임시: 임시 테이블을 원천으로 치환
  SELECT o.origin_asset_id, e.dst_asset_id, e.statement_type, e.user_email, e.job_id, e.creation_time
  FROM raw_edges AS e
  JOIN (SELECT DISTINCT tmp_asset_id, origin_asset_id FROM tmp_origin) AS o
    ON e.src_asset_id = o.tmp_asset_id
  WHERE e.src_is_tmp AND NOT e.dst_is_tmp
)
SELECT DISTINCT
  src_asset_id,
  dst_asset_id,
  'bq_query'                AS relation,
  statement_type,
  user_email,
  job_id                    AS evidence_job_id,
  CAST(NULL AS STRING)      AS evidence_path,
  creation_time             AS observed_at
FROM resolved
WHERE DATE(creation_time, 'Asia/Seoul') = @target_date
  -- 임시 테이블을 거치며 자기 자신으로 돌아온 경우(A → tmp → A) 제외
  AND src_asset_id != dst_asset_id;
