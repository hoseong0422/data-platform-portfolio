-- catalog_pii_patterns: PII 휴리스틱 패턴 (Q-O)
-- yml(config/pii_patterns.yml)을 매일 sync하여 운영.
CREATE TABLE IF NOT EXISTS `analytics-project.data_catalog.catalog_pii_patterns` (
  name                       STRING NOT NULL OPTIONS(description="패턴명 (예: email, phone, ssn). pii_review.matched_pattern 와 매칭"),
  regex                      STRING NOT NULL OPTIONS(description="BigQuery RE2 호환 정규식 (REGEXP_CONTAINS). (?i) prefix로 case-insensitive"),
  min_column_name_length     INT64 OPTIONS(description="이 길이 미만의 컬럼명은 매칭 제외 (너무 짧은 컬럼명 false positive 방지, 예: 3)"),
  enabled                    BOOL OPTIONS(description="활성화 여부. false면 detect 단계에서 skip"),
  description                STRING OPTIONS(description="패턴 설명 (한국어, 운영 참고용)"),
  updated_at                 TIMESTAMP OPTIONS(description="이 row 가 sync 된 시각")
)
OPTIONS(description="PII 휴리스틱 패턴 마스터 (Q-O). config/pii_patterns.yml 에서 매일 truncate-load. detect 시 catalog_columns 와 CROSS JOIN.");
