CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_lineage_columns` (
  src_asset_id     STRING OPTIONS(description="입력 자산. NULL이면 추적 실패 또는 외부 source"),
  src_column       STRING OPTIONS(description="입력 컬럼. NULL이면 추적 실패 (CTE/window 등)"),
  dst_asset_id     STRING NOT NULL OPTIONS(description="출력 자산"),
  dst_column       STRING NOT NULL OPTIONS(description="출력 컬럼"),
  confidence       FLOAT64 OPTIONS(description="신뢰도 (Q-N,Q-W). 1.0=직접매핑, 0.7=SELECT* leaf매핑, 0.6=SELECT* 이름매칭폴백, 0.5=추적실패"),
  parser           STRING OPTIONS(description="lineage 추출 도구. sqlglot | sqlglot_namematch | embulk_yaml | manual"),
  evidence_job_id  STRING OPTIONS(description="근거 BQ job_id (sqlglot 파싱 대상)"),
  observed_at      TIMESTAMP NOT NULL OPTIONS(description="lineage 감지 시각 (BQ job creation_time). 파티션 키")
)
PARTITION BY DATE(observed_at)
CLUSTER BY dst_asset_id, dst_column
OPTIONS(partition_expiration_days=365, description="컬럼 단위 lineage (sqlglot/embulk_yaml 후처리). append-only. 365일 보관.");
