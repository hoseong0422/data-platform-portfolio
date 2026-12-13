CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_lineage` (
  src_asset_id     STRING NOT NULL OPTIONS(description="입력(출발) 자산의 asset_id"),
  dst_asset_id     STRING NOT NULL OPTIONS(description="출력(도착) 자산의 asset_id"),
  relation         STRING NOT NULL OPTIONS(description="관계 종류. bq_query | embulk | looker_query | scheduled_query | bq_view_ref(뷰 DDL 정적 파싱)"),
  statement_type   STRING OPTIONS(description="원본 BQ statement_type (relation=bq_query인 경우)"),
  user_email       STRING OPTIONS(description="lineage 발생 시점 사용자/서비스 계정 (해당 시)"),
  evidence_job_id  STRING OPTIONS(description="근거 BQ job_id 또는 Embulk DAG run_id"),
  evidence_path    STRING OPTIONS(description="근거 파일/리소스 경로 (Embulk yaml 경로 등)"),
  observed_at      TIMESTAMP NOT NULL OPTIONS(description="lineage 감지 시각 (BQ job creation_time 또는 DAG run 시각). 파티션 키")
)
PARTITION BY DATE(observed_at)
CLUSTER BY dst_asset_id, src_asset_id
OPTIONS(partition_expiration_days=365, description="테이블 단위 lineage 엣지 (audit/embulk/looker 출처). append-only, dedup view 별도 운영. 365일 보관.");
