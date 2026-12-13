CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_staging_log_pipeline_issues` (
  snapshot_date  DATE   NOT NULL OPTIONS(description="수집 일자 (KST). 파티션 키"),
  kind           STRING NOT NULL OPTIONS(description="logstash_file_not_shipped | upload_without_logstash_file | load_without_logstash_file | script_not_in_snapshot | logstash_parse_error | stale_snapshot | expired_snapshot | no_vm_snapshot | connect_unreachable | topics_pattern_unsupported | topics_regex_unsupported | topic_sample_error | kafka_ui_unavailable"),
  host           STRING OPTIONS(description="VM 호스트명 또는 Connect 클러스터"),
  path           STRING OPTIONS(description="관련 경로 (conf, 로컬 파일, 스크립트, GCS 스냅샷, REST URL)"),
  detail         STRING OPTIONS(description="파이프라인·잡 이름 또는 오류 메시지")
)
PARTITION BY snapshot_date
OPTIONS(partition_expiration_days=90,
        description="로그 파이프라인 조립 진단 — 리니지로 잇지 못한 설정(파일을 쓰지만 GCS 로 안 옮김, 반대로 없는 파일을 옮김 등)과 수집 이상. 설정 drift 점검용.");
