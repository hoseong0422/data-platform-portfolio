CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_asset_usage` (
  asset_id            STRING NOT NULL OPTIONS(description="논리 자산 키. catalog_usage_daily.asset_id 와 동일 규칙. MERGE 키"),
  last_read_at        TIMESTAMP OPTIONS(description="추적 시작 이후 마지막 참조 시각 (UTC). GREATEST 갱신이라 backfill 순서와 무관하게 안전"),
  last_non_sq_read_at TIMESTAMP OPTIONS(description="예약쿼리도 self-ref(자기 destination 갱신)도 아닌 job 의 마지막 참조 시각. '아무도 안 본다(orphan)' 판정은 이 컬럼 기준 — 예약쿼리 상호 참조나 자기 갱신(MERGE 등)만 있는 자산을 active 로 오판하지 않기 위함"),
  last_reader         STRING OPTIONS(description="last_read_at 시점의 user_email"),
  first_read_seen_at  TIMESTAMP OPTIONS(description="추적 시작 이후 참조가 처음 관측된 시각. '추적 개시 전부터 안 쓰였는지'와 '추적 중 사용이 끊겼는지' 구분용"),
  updated_at          TIMESTAMP NOT NULL OPTIONS(description="이 행이 마지막으로 MERGE 된 시각")
)
CLUSTER BY asset_id
OPTIONS(description="자산별 최종 조회 스냅샷 (무기한 누적). 참조가 한 번이라도 관측된 자산만 행이 존재한다 — orphan 후보는 catalog_assets LEFT JOIN 으로 '행이 없거나 last_non_sq_read_at 이 오래된' 자산. 누적 계수(총 조회 수 등)는 재실행 시 중복 가산되므로 의도적으로 저장하지 않는다 — 윈도우 집계(90일 조회 수, 조회된 가장 오래된 샤드 등)는 catalog_usage_daily 에서 계산. 갱신은 transform/usage_snapshot.sql (GREATEST/LEAST 만 사용, 완전 멱등). 뷰는 referenced_tables 미기록으로 여기 잡히지 않는다 — catalog_usage_daily 한계와 동일");
