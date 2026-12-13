-- 예약쿼리(scheduled query) 카탈로그/자산/lineage 적재 (3단 멀티스테이트먼트)
--
--   ① catalog_scheduled_queries  : audit run 집계(정규화 destination) + DTS staging 조인
--   ② catalog_assets             : bq_scheduled_query_job 자산 MERGE (url 포함)
--   ③ catalog_lineage            : SQ 전용 lineage 보강 (lineage.sql 이 SELECT 제외로 놓친 엣지)
--
-- 식별: 예약쿼리는 statement_type='SCHEDULED_QUERY'(audit 유령값)가 아니라
--       **job_id LIKE 'scheduled_query_%'** 로만 식별한다(Phase 0 검증).
-- destination 정규화: 날짜 샤딩 `_YYYYMMDD`/`_YYYYMM` → `_*` (collect 의 DTS 정규화와 동일 레벨).
-- run 통계 윈도우: 최근 30일 (audit 보관 90일 내). catalog_scheduled_queries.window_days 와 일치.
-- 키 결정(HANDOFF 의 'config_id PK' 에서 변경): MERGE 키 = **정규화 destination**.
--   이유 — 자산 asset_id 가 `scheduled_query:{destination}`, DML형 1 config→다중 destination,
--   audit-only destination 은 config_id 가 없음. config_id 는 nullable 속성으로 보관.
-- verdict(orphan 등)는 destination 의 '조회자' 분석이라 여기서 계산하지 않는다(MCP 동적 계산).
-- 파라미터: @target_date (③ lineage 의 전일 audit 범위). ①② 는 30일 윈도우 리터럴.

-- ───────────────────────────────────────────────────────────────────────
-- ① catalog_scheduled_queries
-- ───────────────────────────────────────────────────────────────────────
MERGE `analytics-project.data_catalog.catalog_scheduled_queries` T
USING (
  WITH sq AS (
    SELECT
      CONCAT(
        destination_table.project_id, '.', destination_table.dataset_id, '.',
        REGEXP_REPLACE(destination_table.table_id, r'_[0-9]{6,8}$', '_*')
      )                                              AS destination,
      job_id,
      statement_type,
      total_bytes_processed,
      creation_time,
      query_hash,
      referenced_tables
    FROM `analytics-project.data_catalog.catalog_audit_jobs`
    WHERE DATE(creation_time, 'Asia/Seoul') >=
          DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL 30 DAY)
      AND STARTS_WITH(job_id, 'scheduled_query_')
      AND destination_table.table_id IS NOT NULL
  ),
  run_agg AS (
    SELECT
      destination,
      COUNT(DISTINCT job_id)                          AS run_count,
      MAX(creation_time)                              AS last_run_at,
      SUM(IFNULL(total_bytes_processed, 0))           AS total_bytes_processed,
      ARRAY_AGG(DISTINCT statement_type IGNORE NULLS) AS statement_types,
      COUNT(DISTINCT query_hash)                      AS distinct_sql
    FROM sq
    GROUP BY destination
  ),
  src_agg AS (
    SELECT
      sq.destination,
      ARRAY_AGG(DISTINCT
        CONCAT(r.project_id, '.', r.dataset_id, '.',
               REGEXP_REPLACE(r.table_id, r'_[0-9]{6,8}$', '_*'))
        IGNORE NULLS
      ) AS source_tables
    FROM sq, UNNEST(referenced_tables) AS r
    WHERE r.table_id IS NOT NULL
      -- 자기 자신 write(MERGE self-ref)는 소스가 아님 → 제외
      AND CONCAT(r.project_id, '.', r.dataset_id, '.',
                 REGEXP_REPLACE(r.table_id, r'_[0-9]{6,8}$', '_*')) != sq.destination
    GROUP BY sq.destination
  ),
  dts AS (
    -- 오늘자(최신 snapshot) DTS staging, destination 당 enabled 우선 1행
    SELECT config_id, display_name, url, schedule, disabled, destination
    FROM `analytics-project.data_catalog.catalog_staging_scheduled_queries`
    WHERE snapshot_date = (
      SELECT MAX(snapshot_date) FROM `analytics-project.data_catalog.catalog_staging_scheduled_queries`
    )
    QUALIFY ROW_NUMBER() OVER (PARTITION BY destination ORDER BY disabled ASC, config_id) = 1
  )
  SELECT
    COALESCE(ra.destination, d.destination)           AS destination,
    d.config_id,
    d.display_name,
    d.url,
    d.schedule,
    d.disabled,
    IFNULL(sa.source_tables, [])                      AS source_tables,
    IFNULL(ra.run_count, 0)                           AS run_count,
    ra.last_run_at,
    IFNULL(ra.total_bytes_processed, 0)               AS total_bytes_processed,
    IFNULL(ra.statement_types, [])                    AS statement_types,
    IFNULL(ra.distinct_sql, 0)                         AS distinct_sql,
    30                                                AS window_days
  FROM run_agg ra
  FULL OUTER JOIN dts d ON d.destination = ra.destination
  LEFT JOIN src_agg sa ON sa.destination = COALESCE(ra.destination, d.destination)
) S
ON T.destination = S.destination
WHEN MATCHED THEN UPDATE SET
  config_id             = S.config_id,
  display_name          = S.display_name,
  url                   = S.url,
  schedule              = S.schedule,
  disabled              = S.disabled,
  source_tables         = S.source_tables,
  statement_types       = S.statement_types,
  run_count             = S.run_count,
  last_run_at           = S.last_run_at,
  total_bytes_processed = S.total_bytes_processed,
  distinct_sql          = S.distinct_sql,
  window_days           = S.window_days,
  last_seen_at          = CURRENT_TIMESTAMP()
WHEN NOT MATCHED BY TARGET THEN
  INSERT (
    destination, config_id, display_name, url, schedule, disabled,
    source_tables, statement_types, run_count, last_run_at,
    total_bytes_processed, distinct_sql, window_days,
    first_seen_at, last_seen_at
  )
  VALUES (
    S.destination, S.config_id, S.display_name, S.url, S.schedule, S.disabled,
    S.source_tables, S.statement_types, S.run_count, S.last_run_at,
    S.total_bytes_processed, S.distinct_sql, S.window_days,
    CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP()
  )
-- 이번 윈도우/DTS 에 더는 없는 destination 은 카탈로그에서 제거 (현재 상태 유지)
WHEN NOT MATCHED BY SOURCE THEN DELETE;

-- ───────────────────────────────────────────────────────────────────────
-- ② catalog_assets — bq_scheduled_query_job
--    catalog_assets MERGE 충돌 방지를 위해 다른 자산 MERGE(finalize/embulk/looker/
--    asset_groups) 이후 직렬 실행 (DAG 의존성에서 보장).
-- ───────────────────────────────────────────────────────────────────────
MERGE `analytics-project.data_catalog.catalog_assets` T
USING (
  SELECT
    CONCAT('scheduled_query:', destination)          AS asset_id,
    'bq_scheduled_query_job'                         AS asset_type,
    COALESCE(display_name, CONCAT('→ ', SPLIT(destination, '.')[OFFSET(2)]))
                                                     AS display_name,
    SPLIT(destination, '.')[OFFSET(0)]               AS project_or_account,
    SPLIT(destination, '.')[OFFSET(1)]               AS namespace,
    SPLIT(destination, '.')[OFFSET(2)]               AS name,
    CAST(NULL AS STRING)                             AS description,
    url                                              AS url,
    TO_JSON(STRUCT(
      config_id                AS config_id,
      schedule                 AS schedule,
      disabled                 AS disabled,
      run_count                AS run_count,
      last_run_at              AS last_run_at,
      total_bytes_processed    AS total_bytes_processed,
      distinct_sql             AS distinct_sql,
      window_days              AS window_days,
      source_tables            AS source_tables,
      statement_types          AS statement_types
    ))                                                AS metadata,
    last_run_at                                      AS last_modified_at
  FROM `analytics-project.data_catalog.catalog_scheduled_queries`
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
  last_modified_at   = S.last_modified_at,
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
    CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(), S.last_modified_at
  );

-- ───────────────────────────────────────────────────────────────────────
-- ③ catalog_lineage — SQ 전용 lineage 보강
--    lineage.sql 은 SELECT-only 를 제외(anonymous temp dst 폭발 방지)하지만,
--    예약쿼리의 SELECT-into-destination 은 '진짜' destination 을 가지므로 lineage 가
--    누락된다. 여기서 job_id 'scheduled_query_%' 이면서 lineage.sql 이 적재하는
--    mutation statement 가 *아닌* SQ run 의 referenced→destination 엣지를 보강한다.
--    (mutation SQ run 은 lineage.sql 이 이미 적재 → 중복 방지로 NOT IN 으로 배제)
--    raw per-shard 유지(lineage.sql 과 동일 레벨), relation='scheduled_query'.
--    idempotent: 같은 @target_date 재실행/backfill 시 중복 방지.
--      relation='scheduled_query' 의 해당 일자분만 DELETE 후 INSERT.
-- ───────────────────────────────────────────────────────────────────────
DELETE FROM `analytics-project.data_catalog.catalog_lineage`
WHERE relation = 'scheduled_query'
  AND DATE(observed_at, 'Asia/Seoul') = @target_date;

INSERT INTO `analytics-project.data_catalog.catalog_lineage` (
  src_asset_id, dst_asset_id, relation,
  statement_type, user_email,
  evidence_job_id, evidence_path, observed_at
)
SELECT
  CONCAT(ref.project_id, '.', ref.dataset_id, '.', ref.table_id)              AS src_asset_id,
  CONCAT(dst.project_id, '.', dst.dataset_id, '.', dst.table_id)              AS dst_asset_id,
  'scheduled_query'                                                            AS relation,
  statement_type,
  user_email,
  job_id                                                                       AS evidence_job_id,
  CAST(NULL AS STRING)                                                         AS evidence_path,
  creation_time                                                                AS observed_at
FROM `analytics-project.data_catalog.catalog_audit_jobs`,
     UNNEST(referenced_tables) AS ref
CROSS JOIN UNNEST([destination_table]) AS dst
WHERE DATE(creation_time, 'Asia/Seoul') = @target_date
  AND STARTS_WITH(job_id, 'scheduled_query_')
  AND dst.table_id IS NOT NULL
  AND ref.table_id IS NOT NULL
  -- lineage.sql 이 이미 적재하는 mutation statement 는 제외(중복 방지) — 나머지(SELECT 등)만 보강
  AND statement_type NOT IN (
    'INSERT', 'UPDATE', 'MERGE',
    'CREATE_TABLE', 'CREATE_TABLE_AS_SELECT',
    'CREATE_OR_REPLACE_TABLE',
    'CREATE_VIEW', 'CREATE_OR_REPLACE_VIEW',
    'CREATE_MATERIALIZED_VIEW'
  )
  -- 자기 자신 참조 제외
  AND NOT (
    ref.project_id = dst.project_id AND
    ref.dataset_id = dst.dataset_id AND
    ref.table_id   = dst.table_id
  );
