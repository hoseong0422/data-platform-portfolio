CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_staging_embulk_configs` (
  config_path         STRING NOT NULL OPTIONS(description="Embulk yml 파일 경로 (repo root 상대)"),
  dag_id              STRING OPTIONS(description="Airflow DAG ID"),
  service_code        STRING OPTIONS(description="서비스 코드 (DAG 파일명 prefix)"),
  schedule_kind       STRING OPTIONS(description="스케줄 유형. daily | hourly | other"),
  source_secret_name  STRING OPTIONS(description="K8s Secret 이름"),
  source_db_alias     STRING OPTIONS(description="Secret → db_alias 매핑 결과"),
  source_table        STRING NOT NULL OPTIONS(description="source MySQL 테이블명"),
  target_project      STRING NOT NULL OPTIONS(description="BQ 적재 대상 project"),
  target_dataset      STRING NOT NULL OPTIONS(description="BQ 적재 대상 dataset"),
  target_table        STRING NOT NULL OPTIONS(description="BQ 적재 대상 테이블"),
  full_scan           BOOL OPTIONS(description="전체 스캔 여부"),
  single_table        BOOL OPTIONS(description="단일 테이블 적재 여부"),
  mode                STRING OPTIONS(description="Embulk output mode"),
  partitioning        STRING OPTIONS(description="BQ 파티션 설정"),
  custom_query        STRING OPTIONS(description="사용자 지정 SELECT 쿼리"),
  yaml_hash           STRING OPTIONS(description="yml 내용 SHA256"),
  snapshot_date       DATE NOT NULL OPTIONS(description="스냅샷 일자 (KST). 파티션 키, 동일 일자 재실행 시 DELETE+INSERT")
)
PARTITION BY snapshot_date
CLUSTER BY dag_id
OPTIONS(description="오늘자 Embulk 설정 파싱 스냅샷. catalog_embulk_configs finalize 의 입력.");
