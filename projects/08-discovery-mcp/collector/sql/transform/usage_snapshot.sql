-- catalog_asset_usage: 자산별 최종 조회 스냅샷 갱신 (누적)
-- 파라미터: @target_date
-- 입력: catalog_usage_daily 의 해당 일자 총계 행(shard_date IS NULL)만.
--
-- 멱등 설계: 업무 필드(last_*, first_*, last_reader)는 GREATEST/LEAST 계열 갱신만
-- 사용해 같은 일자를 재실행해도, backfill 을 역순으로 돌려도 결과가 같다.
-- updated_at 만 매 실행 CURRENT_TIMESTAMP 로 바뀐다(마지막 MERGE 시각 기록이 목적).
-- 누적 카운터(+=)는 재실행 시 중복 가산되므로 의도적으로 두지 않는다 —
-- 윈도우 집계는 catalog_usage_daily 에서 계산.

MERGE `analytics-project.data_catalog.catalog_asset_usage` t
USING (
  SELECT asset_id, first_read_at, last_read_at, last_non_sq_read_at, last_reader
  FROM `analytics-project.data_catalog.catalog_usage_daily`
  WHERE usage_date = @target_date
    AND shard_date IS NULL
) s
ON t.asset_id = s.asset_id
WHEN MATCHED THEN UPDATE SET
  -- MERGE 의 UPDATE SET 우변은 모두 갱신 전 값을 참조하므로 순서 무관
  last_reader = IF(
    s.last_read_at > IFNULL(t.last_read_at, TIMESTAMP '1970-01-01'),
    s.last_reader, t.last_reader),
  last_read_at = GREATEST(IFNULL(t.last_read_at, s.last_read_at), s.last_read_at),
  last_non_sq_read_at = CASE
    WHEN s.last_non_sq_read_at IS NULL THEN t.last_non_sq_read_at
    WHEN t.last_non_sq_read_at IS NULL THEN s.last_non_sq_read_at
    ELSE GREATEST(t.last_non_sq_read_at, s.last_non_sq_read_at)
  END,
  first_read_seen_at = LEAST(IFNULL(t.first_read_seen_at, s.first_read_at), s.first_read_at),
  updated_at = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
  asset_id, last_read_at, last_non_sq_read_at, last_reader,
  first_read_seen_at, updated_at
)
VALUES (
  s.asset_id, s.last_read_at, s.last_non_sq_read_at, s.last_reader,
  s.first_read_at, CURRENT_TIMESTAMP()
);
