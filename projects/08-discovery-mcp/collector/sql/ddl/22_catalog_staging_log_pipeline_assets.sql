CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_staging_log_pipeline_assets` (
  snapshot_date       DATE   NOT NULL OPTIONS(description="수집 일자 (KST). 파티션 키. 같은 일자 재수집은 DELETE → load"),
  asset_id            STRING NOT NULL OPTIONS(description="service:{name} | container:{container_name} | kafka:{cluster}.{topic} | gcs:{bucket}/{prefix}/ | es:{cluster}.{index_pattern}"),
  asset_type          STRING NOT NULL OPTIONS(description="app_service | app_container | kafka_topic | gcs_path | es_index"),
  display_name        STRING OPTIONS(description="표시 이름 (토픽명, GCS prefix, 인덱스 패턴, 서버군)"),
  project_or_account  STRING OPTIONS(description="Kafka 클러스터 / GCS 버킷 / ES 클러스터 / 'kafka'(service)"),
  namespace           STRING OPTIONS(description="중간 분류 — 토픽·컨테이너는 서비스(귀속 못 하면 Kafka 클러스터 / k8s), GCS 는 최상위 prefix, ES 는 클러스터"),
  name                STRING OPTIONS(description="자산 짧은 이름"),
  url                 STRING OPTIONS(description="원본 URL (GCS 콘솔 등)"),
  metadata            JSON   OPTIONS(description="env(prd/stg), consumers/writers(파이프라인·잡·커넥터), producers(생산 컨테이너), sample_status, service 등")
)
PARTITION BY snapshot_date
OPTIONS(partition_expiration_days=90,
        description="로그 파이프라인(Logstash·Jenkins VM 설정 + Kafka Connect) 자산 일일 스냅샷. log_pipeline_finalize 의 catalog_assets MERGE 입력. 수집기: discovery/scripts/collect_log_pipeline.py");
