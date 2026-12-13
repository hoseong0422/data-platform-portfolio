CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_pii_review` (
  asset_id          STRING NOT NULL OPTIONS(description="PII 후보 컬럼이 속한 자산 (catalog_assets FK)"),
  column_name       STRING NOT NULL OPTIONS(description="PII 후보 컬럼명"),
  status            STRING NOT NULL OPTIONS(description="검토 상태. candidate | confirmed | dismissed. confirmed/dismissed는 사용자 검토 후 보존"),
  matched_pattern   STRING OPTIONS(description="매칭된 PII 패턴명 (catalog_pii_patterns.name 참조, 예: email, phone, ssn)"),
  reviewer          STRING OPTIONS(description="검토자 이메일"),
  reviewed_at       TIMESTAMP OPTIONS(description="검토 시각"),
  note              STRING OPTIONS(description="검토 메모 (자유 텍스트)"),
  first_detected_at TIMESTAMP OPTIONS(description="이 컬럼이 PII 후보로 처음 감지된 시각"),
  last_detected_at  TIMESTAMP OPTIONS(description="가장 최근 PII 후보 재감지 시각")
)
CLUSTER BY asset_id, column_name
OPTIONS(description="PII 후보 컬럼 검토 추적 (Q-O). pii_detect 결과 누적 + 사용자 검토 상태 보존. (asset_id, column_name) 단일 키 MERGE.");
