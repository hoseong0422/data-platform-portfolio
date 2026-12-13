-- catalog_pii_review: PII 후보 컬럼 검출 (Q-O)
-- 매칭: catalog_columns.column_name + description ↔ catalog_pii_patterns.regex
-- 동작: 새 후보 → status='candidate', 첫 검출 시각 기록
--       기존 후보 → last_detected_at만 갱신 (status='confirmed'|'dismissed' 보존)
-- min_column_name_length 적용 — 짧은 컬럼명은 매칭 제외

CREATE TEMP TABLE pii_candidates AS
SELECT
  c.asset_id,
  c.column_name,
  p.name                            AS matched_pattern,
  CURRENT_TIMESTAMP()               AS detected_at
FROM `analytics-project.data_catalog.catalog_columns` c
CROSS JOIN `analytics-project.data_catalog.catalog_pii_patterns` p
WHERE p.enabled = TRUE
  AND LENGTH(c.column_name) >= IFNULL(p.min_column_name_length, 1)
  AND (
       REGEXP_CONTAINS(c.column_name, p.regex)
    OR REGEXP_CONTAINS(IFNULL(c.description, ''), p.regex)
  );

MERGE `analytics-project.data_catalog.catalog_pii_review` T
USING (
  -- 같은 (asset_id, column_name)에 여러 패턴 매치 시 첫 매치만 사용 (UI에서 N개 패턴 표시할 거면 별도 보강).
  SELECT
    asset_id, column_name,
    ARRAY_AGG(matched_pattern ORDER BY matched_pattern LIMIT 1)[OFFSET(0)] AS matched_pattern,
    MAX(detected_at)                                                       AS detected_at
  FROM pii_candidates
  GROUP BY asset_id, column_name
) S
ON T.asset_id = S.asset_id AND T.column_name = S.column_name
WHEN MATCHED THEN UPDATE SET
  -- 사용자가 검토한 status는 보존
  matched_pattern  = S.matched_pattern,
  last_detected_at = S.detected_at
WHEN NOT MATCHED THEN
  INSERT (asset_id, column_name, status, matched_pattern,
          reviewer, reviewed_at, note,
          first_detected_at, last_detected_at)
  VALUES (S.asset_id, S.column_name, 'candidate', S.matched_pattern,
          NULL, NULL, NULL,
          S.detected_at, S.detected_at);
