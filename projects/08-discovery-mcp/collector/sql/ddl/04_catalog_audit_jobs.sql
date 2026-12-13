CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_audit_jobs` (
  job_id                  STRING NOT NULL OPTIONS(description="BQ job 고유 ID"),
  project_id              STRING NOT NULL OPTIONS(description="job 실행 프로젝트 (SOURCE_PROJECTS: prod-project | analytics-project). 수집 시 DELETE 범위 키이자 2-part 참조 보정 기준"),
  user_email              STRING OPTIONS(description="실행 사용자 이메일 또는 서비스 계정"),
  statement_type          STRING OPTIONS(description="BQ statement_type. SELECT | INSERT | MERGE | CREATE_TABLE_AS_SELECT | CREATE_VIEW 등"),
  destination_table       STRUCT<
    project_id STRING OPTIONS(description="대상 테이블 project_id"),
    dataset_id STRING OPTIONS(description="대상 테이블 dataset_id"),
    table_id   STRING OPTIONS(description="대상 테이블 table_id")
  > OPTIONS(description="결과 적재 대상 테이블 (있을 경우). lineage dst 추출에 사용"),
  referenced_tables       ARRAY<STRUCT<
    project_id STRING OPTIONS(description="참조 테이블 project_id"),
    dataset_id STRING OPTIONS(description="참조 테이블 dataset_id"),
    table_id   STRING OPTIONS(description="참조 테이블 table_id")
  >> OPTIONS(description="쿼리가 참조한 모든 테이블. lineage src 추출에 사용"),
  creation_time           TIMESTAMP NOT NULL OPTIONS(description="job 생성 시각. 파티션 키"),
  end_time                TIMESTAMP OPTIONS(description="job 종료 시각"),
  total_bytes_processed   INT64 OPTIONS(description="스캔 바이트 (cache hit 제외 빌링 기준)"),
  total_slot_ms           INT64 OPTIONS(description="사용한 slot ms"),
  query_hash              STRING OPTIONS(description="query 텍스트 SHA256 (dedup용 식별자)"),
  query_excerpt           STRING OPTIONS(description="query 앞 8KB까지. 1MB 초과 query는 원본 미보관 (Q-N)"),
  labels                  ARRAY<STRUCT<
    key   STRING OPTIONS(description="label 키"),
    value STRING OPTIONS(description="label 값")
  >> OPTIONS(description="BQ job labels (소스 시스템 식별 등)"),
  parent_job_id           STRING OPTIONS(description="스크립트/세션의 부모 job_id"),
  cache_hit               BOOL OPTIONS(description="결과 캐시 사용 여부"),
  error_result            JSON OPTIONS(description="실패 시 에러 정보 JSON. 성공 job은 NULL")
)
PARTITION BY DATE(creation_time)
CLUSTER BY statement_type, user_email
OPTIONS(partition_expiration_days=90, description="BQ JOBS_BY_PROJECT raw 적재. SOURCE_PROJECTS(prod-project, analytics-project) 각 region-us 기준 전일 1일치 수집. 90일 보관.");
