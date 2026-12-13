CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_columns_history` (
  asset_id         STRING NOT NULL OPTIONS(description="변경이 발생한 자산의 asset_id"),
  column_name      STRING NOT NULL OPTIONS(description="변경된 컬럼명 (RECORD 하위는 dot path)"),
  change_type      STRING NOT NULL OPTIONS(description="변경 종류. added | removed | type_changed | nullable_changed | description_changed | partition_changed | cluster_changed"),
  before_value     STRING OPTIONS(description="변경 전 값. change_type별로 의미가 다름 (예: type_changed면 이전 data_type)"),
  after_value      STRING OPTIONS(description="변경 후 값. change_type별로 의미가 다름"),
  evidence_job_id  STRING OPTIONS(description="변경 원인 BQ job_id (audit log 매칭). NULL이면 미매칭 (B 패스로 감지)"),
  evidence_user    STRING OPTIONS(description="변경 수행자 이메일 (audit log 매칭 시)"),
  evidence_ddl     STRING OPTIONS(description="DDL 쿼리 excerpt (앞 8KB). audit log 매칭 시 채워짐"),
  observed_at      TIMESTAMP NOT NULL OPTIONS(description="변경 감지 시각 (수집기 실행 시점, KST 기준)")
)
PARTITION BY DATE(observed_at)
CLUSTER BY asset_id, column_name
OPTIONS(description="컬럼 변경 이력 (Q-Q B+D 하이브리드). 변경분만 append. observed_at 일자별 파티션, 영구 보관.");
