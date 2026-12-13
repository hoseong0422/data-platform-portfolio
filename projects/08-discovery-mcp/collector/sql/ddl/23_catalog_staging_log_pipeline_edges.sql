CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_staging_log_pipeline_edges` (
  snapshot_date    DATE   NOT NULL OPTIONS(description="수집 일자 (KST). 파티션 키"),
  src_asset_id     STRING NOT NULL OPTIONS(description="입력 자산 (service:/container:/kafka:/gcs:)"),
  dst_asset_id     STRING NOT NULL OPTIONS(description="출력 자산 (kafka:/gcs:/es:/BQ 테이블·샤드 그룹 {proj}.{ds}.{prefix}_*)"),
  relation         STRING NOT NULL OPTIONS(description="service_owns | kafka_produce | logstash | kafka_connect | log_load"),
  statement_type   STRING OPTIONS(description="service_owns: CONTAINER_RULE/TOPIC_FALLBACK, kafka_produce: LOG_RECORD(container→topic)/PREFIX_RULE/CONNECT_CLUSTER/CONF_DIR(service→topic), logstash: FILE_TO_GCS/BQ_STREAM/ES_OUTPUT, kafka_connect: GCS_SINK/BQ_SINK/ES_SINK, log_load: LOAD_FROM_GCS/LOAD_FROM_LOCAL"),
  user_email       STRING OPTIONS(description="적재 계정 (log_load). Jenkins·VM 적재는 legacy-loader"),
  evidence_job_id  STRING OPTIONS(description="jenkins:{job} | logstash:{host}/{pipeline_id} | kafka_connect:{cluster}/{connector} | service_attribution:{근거} | kafka_ui:message_sample"),
  evidence_path    STRING OPTIONS(description="근거 설정 경로 ({host}:/etc/logstash/conf.d/... 등)"),
  metadata         JSON   OPTIONS(description="conditional(조건 분기 출력), via_file(조인에 쓴 로컬 파일 디렉터리), connector state 등 — catalog_lineage 에는 없는 부가 정보")
)
PARTITION BY snapshot_date
OPTIONS(partition_expiration_days=90,
        description="로그 파이프라인 엣지 일일 스냅샷. log_pipeline_finalize 가 catalog_lineage 로 옮긴다.");
