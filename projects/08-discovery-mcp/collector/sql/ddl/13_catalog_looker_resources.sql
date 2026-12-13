CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_looker_resources` (
  type               STRING NOT NULL OPTIONS(description="Looker 리소스 종류. report | datasource"),
  id                 STRING NOT NULL OPTIONS(description="Looker UUID (36자). MERGE 키"),
  display_name       STRING OPTIONS(description="표시 이름. NULL이면 UI에서 id로 fallback (Q-7)"),
  url                STRING OPTIONS(description="Looker Studio URL. report=https://lookerstudio.google.com/reporting/{id}, datasource=/datasources/{id}"),
  first_seen_at      TIMESTAMP OPTIONS(description="이 리소스가 카탈로그에 처음 감지된 시각"),
  last_seen_at       TIMESTAMP OPTIONS(description="가장 최근 감지된 시각 (BQ audit log query)"),
  seen_user_emails   ARRAY<STRING> OPTIONS(description="이 리소스를 사용한 사용자 이메일 누적 (Q-E, 중복 제거)"),
  related_bq_assets  ARRAY<STRING> OPTIONS(description="이 리소스가 참조한 BQ asset_id 누적 배열")
)
CLUSTER BY type, id
OPTIONS(description="Looker Studio 리소스 (Report/DataSource) 누적 메타. (type, id) 단일 키 MERGE.");
