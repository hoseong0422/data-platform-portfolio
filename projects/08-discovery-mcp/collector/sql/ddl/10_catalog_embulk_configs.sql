CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_embulk_configs` (
  config_path         STRING NOT NULL OPTIONS(description="Embulk yml 파일 경로 (airflow-dags repo root 기준 상대경로). MERGE 키"),
  dag_id              STRING OPTIONS(description="Airflow DAG ID (.py 파일명에서 추출)"),
  service_code        STRING OPTIONS(description="서비스 코드. DAG 파일명 prefix (예: A001, C004)"),
  schedule_kind       STRING OPTIONS(description="스케줄 유형. daily | hourly | other"),
  source_secret_name  STRING OPTIONS(description="K8s Secret 이름 (DB 접근 자격증명). multi-secret DAG는 첫 매치 (v1)"),
  source_db_alias     STRING OPTIONS(description="Secret name → db_alias 매핑 결과 (config/db_alias_map.yml). 미매핑 시 NULL"),
  source_table        STRING NOT NULL OPTIONS(description="source MySQL 테이블명"),
  target_project      STRING NOT NULL OPTIONS(description="BQ 적재 대상 project (회사 데이터 BQ, prod-project)"),
  target_dataset      STRING NOT NULL OPTIONS(description="BQ 적재 대상 dataset (yml의 default dataset 또는 task별 추출)"),
  target_table        STRING NOT NULL OPTIONS(description="BQ 적재 대상 테이블명. yml에 명시되면 그대로, 미명시면 prefix + source_table"),
  full_scan           BOOL OPTIONS(description="전체 스캔 여부. true=full, false=incremental"),
  single_table        BOOL OPTIONS(description="단일 테이블 적재 DAG 여부"),
  mode                STRING OPTIONS(description="Embulk output mode (replace | append | merge 등)"),
  partitioning        STRING OPTIONS(description="BQ 적재 시 파티션 설정 (있을 경우)"),
  custom_query        STRING OPTIONS(description="사용자 지정 SELECT 쿼리 (있을 경우, append 8KB 까지)"),
  yaml_hash           STRING OPTIONS(description="yml 파일 내용 SHA256 (변경 감지용)"),
  parsed_at           TIMESTAMP OPTIONS(description="이 row가 파싱된 시각")
)
CLUSTER BY dag_id, source_table
OPTIONS(description="Embulk 설정 파싱 결과 현재 상태. airflow-dags repo의 yml + .py 통합. config_path 단일 키 MERGE.");
