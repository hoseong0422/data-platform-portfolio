CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_scheduled_queries` (
  destination          STRING NOT NULL OPTIONS(description="정규화 destination `project.dataset.table[_*]` (날짜 샤딩 `_YYYYMMDD`/`_YYYYMM`→`_*`). 예약쿼리 1개가 만드는 결과 테이블의 논리 단위. MERGE 키이자 catalog_assets asset_id 의 `scheduled_query:` 뒤 부분"),
  config_id            STRING OPTIONS(description="DTS transfer config id. NULL=audit 에만 있고 DTS config 없음(삭제/권한). DML형 다중 destination 은 같은 config_id 를 공유"),
  display_name         STRING OPTIONS(description="DTS 예약쿼리 사람용 이름. NULL 이면 destination 기반 합성(MCP 쪽 폴백)"),
  url                  STRING OPTIONS(description="BQ 콘솔 예약쿼리 설정/실행이력 deeplink (config_id 기반). 정리 작업 시 바로 이동"),
  schedule             STRING OPTIONS(description="DTS 스케줄 문구 (예: 'every 24 hours', cron). NULL=on-demand 또는 config 없음"),
  disabled             BOOL OPTIONS(description="DTS config disabled 여부. True 인데 run_count>0 이면 추가 정리 신호"),
  source_tables        ARRAY<STRING> OPTIONS(description="예약쿼리 run 의 referenced_tables(정규화) 합집합 — 이 결과 테이블을 만들기 위해 읽는 소스들"),
  statement_types      ARRAY<STRING> OPTIONS(description="예약쿼리 run 의 statement_type 집합 (SELECT/MERGE/INSERT/CREATE_TABLE_AS_SELECT 등). 'SCHEDULED_QUERY' 는 audit 유령값이라 등장하지 않음"),
  run_count            INT64 OPTIONS(description="집계 윈도우(window_days) 내 실행 횟수 (distinct job_id)"),
  last_run_at          TIMESTAMP OPTIONS(description="가장 최근 실행 시각 (UTC)"),
  total_bytes_processed INT64 OPTIONS(description="윈도우 내 예약쿼리 run 의 총 스캔 바이트 (비용 근사)"),
  distinct_sql         INT64 OPTIONS(description="윈도우 내 distinct query_hash 수 (쿼리 본문 변형 횟수)"),
  window_days          INT64 OPTIONS(description="run 통계 집계 윈도우(일). transform 상수와 일치"),
  first_seen_at        TIMESTAMP OPTIONS(description="카탈로그가 이 destination 을 처음 인식한 시각"),
  last_seen_at         TIMESTAMP OPTIONS(description="가장 최근 transform 에서 관측된 시각")
)
CLUSTER BY destination
OPTIONS(description="BigQuery 예약쿼리(scheduled query) 카탈로그. catalog_audit_jobs(job_id 'scheduled_query_%') 의 run 집계 + DTS config 메타(이름/URL/스케줄)를 정규화 destination 단위로 결합. MERGE 키=destination. verdict(orphan 등 정리 판정)는 destination 의 '조회자' 분석이 필요해 MCP 가 audit 에서 동적 계산한다(여기 미저장).");
