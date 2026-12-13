-- catalog_audit_jobs: 전일 1일치 BQ audit log 적재
-- 파라미터: @target_date (DATE, KST 전일) / ${SOURCE_PROJECT} (수집 source 프로젝트 id)
-- idempotent: 같은 (target_date, source_project) 재실행 시 DELETE → INSERT
-- 권한: bigquery.jobs.listAll on ${SOURCE_PROJECT} + bigquery.dataEditor on analytics-project.data_catalog
--
-- ${SOURCE_PROJECT} 는 값 바인딩(@target_date)이 아니라 DAG 의 _read_sql() 이 수행하는
-- **텍스트 치환**이다 — BQ 는 테이블 경로를 변수로 받을 수 없어 식별자는 치환할 수밖에 없다.
-- 그래서 @ 가 아닌 ${} 표기로 구분한다. SOURCE_PROJECTS 의 프로젝트마다 task 가 하나씩 생성된다.

-- DELETE 를 project_id 로도 좁히는 게 핵심 — 안 그러면 나중에 끝난 프로젝트 task 가
-- 먼저 적재된 다른 프로젝트의 같은 날짜분을 통째로 지운다.
DELETE FROM `analytics-project.data_catalog.catalog_audit_jobs`
WHERE DATE(creation_time, 'Asia/Seoul') = @target_date
  AND project_id = '${SOURCE_PROJECT}';

INSERT INTO `analytics-project.data_catalog.catalog_audit_jobs` (
  job_id, project_id, user_email, statement_type,
  destination_table, referenced_tables,
  creation_time, end_time,
  total_bytes_processed, total_slot_ms,
  query_hash, query_excerpt,
  labels, parent_job_id, cache_hit, error_result
)
SELECT
  job_id,
  project_id,
  user_email,
  statement_type,
  destination_table,
  referenced_tables,
  creation_time,
  end_time,
  total_bytes_processed,
  total_slot_ms,
  TO_HEX(SHA256(IFNULL(query, ''))) AS query_hash,
  SUBSTR(IFNULL(query, ''), 1, 8192) AS query_excerpt,
  labels,
  parent_job_id,
  cache_hit,
  TO_JSON(error_result) AS error_result
FROM `${SOURCE_PROJECT}.region-us`.INFORMATION_SCHEMA.JOBS_BY_PROJECT
WHERE creation_time >= TIMESTAMP(@target_date, 'Asia/Seoul')
  AND creation_time <  TIMESTAMP(DATE_ADD(@target_date, INTERVAL 1 DAY), 'Asia/Seoul')
  AND job_type = 'QUERY'
  AND state = 'DONE'
  AND error_result IS NULL
  AND statement_type IN (
    'CREATE_TABLE_AS_SELECT', 'MERGE', 'INSERT', 'UPDATE',
    'CREATE_TABLE', 'CREATE_VIEW', 'CREATE_MATERIALIZED_VIEW',
    'SELECT', 'ALTER_TABLE',
    'CREATE_OR_REPLACE_TABLE', 'CREATE_OR_REPLACE_VIEW'
  )
  -- 데이터셋 allowlist 가 있는 프로젝트만 조건이 렌더링된다(없으면 빈 문자열).
  -- job 은 dataset 단위가 아니므로 "허용 데이터셋을 읽거나 쓴 job" 으로 해석한다.
  ${DATASET_FILTER_AUDIT};
  -- 주: 예약쿼리는 statement_type='SCHEDULED_QUERY' 가 아니라 실제 statement(SELECT/MERGE 등)
  --     으로 기록되고 job_id 'scheduled_query_%' 로만 식별된다 → 'SCHEDULED_QUERY' 는 유령값(제거).
