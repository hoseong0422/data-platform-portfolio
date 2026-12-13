CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_assets` (
  asset_id            STRING NOT NULL OPTIONS(description="자산 고유 식별자. bq_table=`{project}.{dataset}.{table}`, looker_report=`looker_report:{uuid}`, mysql_table=`mysql:{db_alias}.{table}` 등"),
  asset_type          STRING NOT NULL OPTIONS(description="자산 유형. bq_table | bq_view | bq_materialized_view | bq_external | bq_sharded_group | mysql_table | embulk_job | looker_report | looker_datasource"),
  display_name        STRING OPTIONS(description="UI 표시용 이름. NULL이면 asset_id의 마지막 segment로 fallback"),
  project_or_account  STRING OPTIONS(description="자산 소속 식별자. BQ project_id, MySQL db_alias, Looker account 등"),
  namespace           STRING OPTIONS(description="중간 분류. BQ dataset_id, MySQL schema, Looker workspace 등"),
  name                STRING OPTIONS(description="자산의 짧은 이름 (테이블명, 리포트명 등)"),
  owners              ARRAY<STRING> OPTIONS(description="자산 소유자 목록. analytics-project bq_table/bq_sharded_group 은 생성자 이력(catalog_table_owners)의 owner(BQ 라벨 형식, 예: hong_gildong) 1개 — task_apply_owners 가 채움. 그 외 자산은 비어 있음"),
  tags                ARRAY<STRING> OPTIONS(description="검색용 태그 배열"),
  description         STRING OPTIONS(description="자산 설명. BQ 테이블 description, MySQL TABLE_COMMENT, Looker 리포트 설명 등 원본 그대로"),
  url                 STRING OPTIONS(description="자산 원본 URL. BQ 콘솔 deeplink, Looker Studio URL 등"),
  metadata            JSON OPTIONS(description="자산별 부가 정보 JSON. 소스별 네임스페이스 키로 병합: $.embulk(embulk_dag_ids/bq_targets), $.mysql(engine/primary_key/source_database), $.shard_group_id(BQ 샤딩그룹) 등"),
  first_seen_at       TIMESTAMP OPTIONS(description="카탈로그가 자산을 처음 인식한 시각"),
  last_seen_at        TIMESTAMP OPTIONS(description="가장 최근 수집기에서 관측된 시각"),
  last_modified_at    TIMESTAMP OPTIONS(description="원본 자산의 최종 수정 시각 (BQ last_modified_time 등)")
)
CLUSTER BY asset_type, asset_id
OPTIONS(description="모든 데이터 자산 통합 카탈로그 (BQ/MySQL/Looker/Embulk job). asset_id 단일 키로 MERGE 갱신.");
