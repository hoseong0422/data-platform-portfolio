CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_staging_scheduled_queries` (
  config_id        STRING NOT NULL OPTIONS(description="DTS transfer config id (prod-project/us)"),
  display_name     STRING OPTIONS(description="DTS 예약쿼리 사람용 이름"),
  url              STRING OPTIONS(description="BQ 콘솔 예약쿼리 deeplink (config_id 기반)"),
  schedule         STRING OPTIONS(description="DTS 스케줄 문구 (cron/every N)"),
  disabled         BOOL OPTIONS(description="DTS config disabled 여부"),
  destination      STRING NOT NULL OPTIONS(description="정규화 destination `project.dataset.table[_*]`. 템플릿형은 destination_table_name_template, DML형은 쿼리 본문 INSERT/MERGE/CREATE 대상에서 추출(다중이면 config 당 여러 row)"),
  dataset          STRING OPTIONS(description="DTS destination_dataset_id"),
  table_template   STRING OPTIONS(description="DTS destination_table_name_template (DML형은 비어있음)"),
  data_source_id   STRING OPTIONS(description="DTS data_source_id (예약쿼리는 'scheduled_query')"),
  snapshot_date    DATE NOT NULL OPTIONS(description="스냅샷 일자 (KST). 파티션 키, 동일 일자 재실행 시 DELETE+INSERT")
)
PARTITION BY snapshot_date
CLUSTER BY config_id
OPTIONS(description="DTS list_transfer_configs 수집 결과의 일일 스냅샷. scheduled_query_assets transform 이 catalog_audit_jobs 와 destination 으로 조인하는 입력. 한 config 가 여러 destination(DML 다중 타깃)을 만들면 destination 당 한 row.");
