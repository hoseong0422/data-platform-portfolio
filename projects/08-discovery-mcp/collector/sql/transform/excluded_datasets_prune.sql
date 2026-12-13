-- EXCLUDED_DATASETS 자산 정리 — 매일 실행 (멱등)
--
-- 대상: DAG 의 `EXCLUDED_DATASETS` 에 적힌 (프로젝트, 데이터셋) 의 자산 전부.
--   `${EXCLUDED_ASSET_PREFIXES:<컬럼식>}` 이 `STARTS_WITH(<컬럼식>, 'proj.dataset.')` 조건으로
--   렌더링된다. 목록이 비어 있으면 `FALSE` 로 렌더링돼 아무것도 지우지 않는다.
--
-- 왜 필요한가 — 수집(collect) 에서 걸러도 그것만으로는 사라지지 않는다:
--   ① `assets_finalize.sql` 이 UPSERT only 라 이미 적재된 자산은 그대로 남는다
--      (도입 시점 잔존분: prod-project.airflow_test 자산 2,928 / 컬럼 39,835).
--   ② collect 를 거치지 않고 catalog_assets 에 쓰는 writer 가 따로 있다 —
--      `scheduled_query_assets.sql`(예약쿼리 destination), `asset_groups.sql`(샤딩 그룹).
--   ③ `lineage.sql` / `parsers/view_lineage.py` 는 audit·뷰 DDL 에서 엣지를 만들므로
--      제외 데이터셋을 가리키는 엣지가 매일 새로 생긴다.
-- 그래서 모든 writer 가 끝난 뒤 이 정리를 돌려 "카탈로그에는 없다" 를 보장한다.
--
-- 대상 식별을 catalog_assets 조회가 아니라 **asset_id 접두사**로 하는 이유: 자산 본체를
-- 지운 다음 날부터는 catalog_assets 에 행이 없어서, 자산 join 방식으로는 그날 새로 생긴
-- lineage 엣지를 못 찾고 dangling 으로 쌓인다.
--
-- 멱등: 조건이 곧 대상이라 반복 실행해도 동일 결과(이미 지웠으면 0행).
-- 순서: 참조(컬럼·lineage·PII)를 먼저 지우고 자산 본체를 마지막에 지운다.

-- 1) 컬럼 + 컬럼 변경 이력
DELETE FROM `analytics-project.data_catalog.catalog_columns`
WHERE ${EXCLUDED_ASSET_PREFIXES:asset_id};

DELETE FROM `analytics-project.data_catalog.catalog_columns_history`
WHERE ${EXCLUDED_ASSET_PREFIXES:asset_id};

-- 2) asset-level lineage (엣지 양끝 중 어느 쪽이든)
DELETE FROM `analytics-project.data_catalog.catalog_lineage`
WHERE ${EXCLUDED_ASSET_PREFIXES:src_asset_id}
   OR ${EXCLUDED_ASSET_PREFIXES:dst_asset_id};

-- 3) column-level lineage
DELETE FROM `analytics-project.data_catalog.catalog_lineage_columns`
WHERE ${EXCLUDED_ASSET_PREFIXES:src_asset_id}
   OR ${EXCLUDED_ASSET_PREFIXES:dst_asset_id};

-- 4) PII 검토 큐
DELETE FROM `analytics-project.data_catalog.catalog_pii_review`
WHERE ${EXCLUDED_ASSET_PREFIXES:asset_id};

-- 5) 자산 본체 (반드시 1~4 이후)
DELETE FROM `analytics-project.data_catalog.catalog_assets`
WHERE ${EXCLUDED_ASSET_PREFIXES:asset_id};

-- 6) staging 잔존분. collect 단계에서 이미 걸러지지만, 필터 도입 전 스냅샷이 남아 있으면
--    finalize 가 다시 살려낼 수 있으므로 같은 기준으로 지운다.
DELETE FROM `analytics-project.data_catalog.catalog_staging_assets`
WHERE ${EXCLUDED_ASSET_PREFIXES:asset_id};

DELETE FROM `analytics-project.data_catalog.catalog_staging_columns`
WHERE ${EXCLUDED_ASSET_PREFIXES:asset_id};
