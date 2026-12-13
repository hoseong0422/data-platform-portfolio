CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_usage_daily` (
  usage_date          DATE NOT NULL OPTIONS(description="집계 대상 일자 (KST, @target_date). 파티션 키"),
  asset_id            STRING NOT NULL OPTIONS(description="논리 자산 키 `project.dataset.table[_*]`. 샤드/와일드카드 참조는 그룹 키(`prefix_*`)로 정규화해 catalog_assets 의 bq_sharded_group asset_id 와 일치시킨다. 그룹 자산이 없는 직접 참조는 원본 테이블명 유지"),
  shard_date          DATE OPTIONS(description="직접 참조된 샤드의 날짜 (`_YYYYMMDD` suffix 파싱). NULL = 자산 단위 일일 총계 행. 와일드카드(`_*`) 조회는 referenced_tables 에 리터럴만 남아 실제 읽힌 샤드를 알 수 없으므로 총계 행에만 반영된다"),
  read_jobs           INT64 NOT NULL OPTIONS(description="이 자산(또는 이 샤드)을 참조한 distinct job 수"),
  sq_read_jobs        INT64 NOT NULL OPTIONS(description="그중 예약쿼리(job_id 'scheduled_query_%') job 수. pipeline_only 판정용"),
  self_read_jobs      INT64 NOT NULL OPTIONS(description="그중 destination 이 자기 자신(그룹 키 기준)인 job 수 — MERGE/샤드 갱신 등 self-ref. '진짜 조회자' 계산 시 제외"),
  wildcard_read_jobs  INT64 NOT NULL OPTIONS(description="그중 와일드카드(`*` 리터럴) 참조 job 수"),
  distinct_readers    INT64 NOT NULL OPTIONS(description="distinct user_email 수"),
  first_read_at       TIMESTAMP OPTIONS(description="해당 일자 내 최초 참조 시각 (UTC). 스냅샷의 first_read_seen_at 입력"),
  last_read_at        TIMESTAMP OPTIONS(description="해당 일자 내 마지막 참조 시각 (UTC)"),
  last_non_sq_read_at TIMESTAMP OPTIONS(description="해당 일자 내 예약쿼리도 self-ref 도 아닌 job 의 마지막 참조 시각 — '진짜 외부 조회' 기준. orphan 판정 핵심"),
  last_reader         STRING OPTIONS(description="해당 일자 내 마지막 참조 user_email"),
  in_catalog          BOOL NOT NULL OPTIONS(description="asset_id 가 catalog_assets 에 존재하는지. FALSE = 수집 범위 밖/삭제됨/미등록 참조 (dangling)")
)
PARTITION BY usage_date
CLUSTER BY asset_id
OPTIONS(
  partition_expiration_days=400,
  description="자산별 일일 조회 사실 테이블. 전일 catalog_audit_jobs.referenced_tables 를 논리 자산 키로 정규화해 적재 (transform/usage_daily.sql). catalog_audit_jobs 90일 만료를 넘어 사용 이력을 보존한다. 행 단위: shard_date NULL 행 = 자산당 1행 일일 총계(job 은 distinct 집계), shard_date 있는 행 = 직접 참조된 샤드 상세(총계의 부분 정보 — 한 job 이 샤드 여러 개를 읽으면 샤드 행마다 계수됨). 알려진 한계: ① 뷰는 referenced_tables 에 안 잡힌다(BQ 가 base 테이블로 확장 기록, 실측 뷰 264개 전부 0건) — 뷰 사용 추적은 이 테이블로 불가 ② 와일드카드 조회는 어떤 샤드를 읽었는지 기록되지 않아 샤드 상세는 직접 참조분만 커버(실측: 조회된 샤드 그룹의 약 40%)"
);
