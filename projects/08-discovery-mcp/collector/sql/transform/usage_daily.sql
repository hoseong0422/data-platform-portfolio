-- catalog_usage_daily: 전일 audit 의 referenced_tables 를 논리 자산 단위 일일 사용 사실로 적재
-- 파라미터: @target_date
-- idempotent: 해당 usage_date 파티션만 DELETE 후 INSERT (다른 일자 미접촉)
--
-- 행 단위 2종:
--   ① shard_date NULL  = 자산당 1행 일일 총계 (job 은 자산 단위 distinct 계수)
--   ② shard_date NOT NULL = 직접 참조된 샤드 상세. 와일드카드(`prefix_*`) 조회는
--     referenced_tables 에 리터럴만 남아 실제 읽힌 샤드를 알 수 없으므로 ①에만 반영된다.
--
-- 정규화 규칙 (asset_groups.sql 의 그룹 키와 정합):
--   1) 부분 와일드카드 `_2026*` / `_20*` / `_202606*` → `_*`  (audit 실측 변형 7종)
--   2) 샤드 suffix `_YYYYMMDD[_HHMM|HH]` → `_*`
--   3) 1)이 만든 복합 잔여 `_YYYYMMDD_*` → `_*`  (예: `t_20260601_0240*` → 1)에서
--      `t_20260601_*` 가 되는데 2)는 끝이 `_*` 라 매칭 못 하므로 별도 단계 필요)
--   단, 그룹 정규화 귀속은 catalog_assets 에 해당 bq_sharded_group 이 있을 때만 —
--   단독 스냅샷 테이블(예: foo_20250101 1개짜리)을 유령 그룹으로 오정규화하지 않기 위함.
--
-- 알려진 한계 (DDL 20 description 과 동일):
--   * 뷰는 referenced_tables 에 기록되지 않는다 (BQ 가 base 테이블로 확장해 기록).
--     뷰 사용 추적은 이 테이블로 불가 — query_excerpt 텍스트 매칭 또는 Data Access
--     감사 로그 싱크가 별도로 필요하다.
--   * audit 에는 수집 대상 프로젝트에서 "실행된" job 만 있다. 수집 범위 밖 프로젝트에서
--     실행되어 우리 테이블을 읽는 job 은 잡히지 않는다.

DELETE FROM `analytics-project.data_catalog.catalog_usage_daily`
WHERE usage_date = @target_date;

INSERT INTO `analytics-project.data_catalog.catalog_usage_daily` (
  usage_date, asset_id, shard_date,
  read_jobs, sq_read_jobs, self_read_jobs, wildcard_read_jobs,
  distinct_readers, first_read_at, last_read_at, last_non_sq_read_at,
  last_reader, in_catalog
)
WITH refs AS (
  SELECT
    j.job_id,
    j.user_email,
    j.creation_time,
    STARTS_WITH(j.job_id, 'scheduled_query_')                       AS is_sq,
    r.project_id,
    r.dataset_id,
    r.table_id,
    STRPOS(r.table_id, '*') > 0                                     AS is_wildcard,
    j.destination_table
  FROM `analytics-project.data_catalog.catalog_audit_jobs` j,
       UNNEST(j.referenced_tables) AS r
  WHERE DATE(j.creation_time, 'Asia/Seoul') = @target_date
    AND r.table_id IS NOT NULL
    -- 자산 제외 기준(collect SQL 과 동일: `_` 시작, LOAD_TEMP_) + 조회 노이즈
    -- (익명 캐시 데이터셋 `_...`, INFORMATION_SCHEMA 메타 조회)
    AND NOT STARTS_WITH(r.dataset_id, '_')
    AND r.dataset_id != 'INFORMATION_SCHEMA'
    AND NOT STARTS_WITH(r.table_id, '_')
    AND NOT STARTS_WITH(r.table_id, 'LOAD_TEMP_')
),
keyed AS (
  SELECT
    refs.*,
    CONCAT(project_id, '.', dataset_id, '.', table_id)              AS raw_key,
    CONCAT(project_id, '.', dataset_id, '.',
      REGEXP_REPLACE(
        REGEXP_REPLACE(
          REGEXP_REPLACE(table_id, r'_[0-9]*\*$', '_*'),
          r'_\d{8}(_\d{4}|[01]\d|2[0-3])?$', '_*'),
        r'_\d{8}_\*$', '_*'))                                       AS group_key,
    SAFE.PARSE_DATE('%Y%m%d',
      REGEXP_EXTRACT(table_id, r'_(\d{8})(?:_\d{4}|[01]\d|2[0-3])?$')) AS ref_shard_date,
    IF(destination_table.table_id IS NULL, NULL,
      CONCAT(destination_table.project_id, '.', destination_table.dataset_id, '.',
        REGEXP_REPLACE(
          REGEXP_REPLACE(
            REGEXP_REPLACE(destination_table.table_id, r'_[0-9]*\*$', '_*'),
            r'_\d{8}(_\d{4}|[01]\d|2[0-3])?$', '_*'),
          r'_\d{8}_\*$', '_*')))                                    AS dst_group_key
  FROM refs
),
resolved AS (
  SELECT
    k.*,
    CASE
      WHEN g.asset_id IS NOT NULL THEN k.group_key  -- 그룹 자산 존재 → 그룹으로 귀속
      WHEN k.is_wildcard          THEN k.group_key  -- 그룹 미등록 와일드카드 → 그룹 키 유지(dangling)
      ELSE k.raw_key                                -- 단독 테이블 → 원본 이름 그대로
    END                                             AS asset_key,
    (g.asset_id IS NOT NULL)                        AS grouped,
    IFNULL(k.group_key = k.dst_group_key, FALSE)    AS is_self
  FROM keyed k
  LEFT JOIN `analytics-project.data_catalog.catalog_assets` g
    ON g.asset_id = k.group_key AND g.asset_type = 'bq_sharded_group'
),
-- ① 자산 단위 일일 총계
totals AS (
  SELECT
    asset_key,
    CAST(NULL AS DATE)                                              AS shard_date,
    COUNT(DISTINCT job_id)                                          AS read_jobs,
    COUNT(DISTINCT IF(is_sq, job_id, NULL))                         AS sq_read_jobs,
    COUNT(DISTINCT IF(is_self, job_id, NULL))                       AS self_read_jobs,
    COUNT(DISTINCT IF(is_wildcard, job_id, NULL))                   AS wildcard_read_jobs,
    COUNT(DISTINCT user_email)                                      AS distinct_readers,
    MIN(creation_time)                                              AS first_read_at,
    MAX(creation_time)                                              AS last_read_at,
    -- 예약쿼리도 self-ref 도 아닌 "진짜 외부 조회"의 마지막 시각 — orphan 판정 기준.
    -- self-ref 를 빼지 않으면 자기 갱신(MERGE 등)만 있는 자산이 active 로 오판된다.
    MAX(IF(NOT is_sq AND NOT is_self, creation_time, NULL))         AS last_non_sq_read_at,
    ARRAY_AGG(user_email ORDER BY creation_time DESC, job_id DESC LIMIT 1)[OFFSET(0)] AS last_reader
  FROM resolved
  GROUP BY asset_key
),
-- ② 직접 참조된 샤드 상세 (그룹 귀속 자산만)
shard_detail AS (
  SELECT
    asset_key,
    ref_shard_date                                                  AS shard_date,
    COUNT(DISTINCT job_id)                                          AS read_jobs,
    COUNT(DISTINCT IF(is_sq, job_id, NULL))                         AS sq_read_jobs,
    COUNT(DISTINCT IF(is_self, job_id, NULL))                       AS self_read_jobs,
    0                                                               AS wildcard_read_jobs,
    COUNT(DISTINCT user_email)                                      AS distinct_readers,
    MIN(creation_time)                                              AS first_read_at,
    MAX(creation_time)                                              AS last_read_at,
    MAX(IF(NOT is_sq AND NOT is_self, creation_time, NULL))         AS last_non_sq_read_at,
    ARRAY_AGG(user_email ORDER BY creation_time DESC, job_id DESC LIMIT 1)[OFFSET(0)] AS last_reader
  FROM resolved
  WHERE grouped AND NOT is_wildcard AND ref_shard_date IS NOT NULL
  GROUP BY asset_key, ref_shard_date
)
SELECT
  @target_date                                                      AS usage_date,
  u.asset_key                                                       AS asset_id,
  u.shard_date,
  u.read_jobs,
  u.sq_read_jobs,
  u.self_read_jobs,
  u.wildcard_read_jobs,
  u.distinct_readers,
  u.first_read_at,
  u.last_read_at,
  u.last_non_sq_read_at,
  u.last_reader,
  (a.asset_id IS NOT NULL)                                          AS in_catalog
FROM (
  SELECT * FROM totals
  UNION ALL
  SELECT * FROM shard_detail
) u
LEFT JOIN `analytics-project.data_catalog.catalog_assets` a
  ON a.asset_id = u.asset_key;
