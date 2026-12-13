# 카탈로그의 데이터 모델과 재처리 계약

첨부된 DDL과 변환 SQL에서 확인한 설계다. 테이블 이름을 나열하는 대신 행의 단위와 갱신 범위를 구분했다. BigQuery에 물리적인 PK 제약을 선언한 모델은 아니며, 키의 유일성은 적재 로직이 유지해야 한다.

| 테이블 | 행의 단위와 논리 키 | 갱신·조회 설계 |
| --- | --- | --- |
| `catalog_assets` | 원천 경로를 정규화한 자산 1개, `asset_id` | MERGE로 현재 상태 갱신. `asset_type`, `asset_id`로 클러스터링 |
| `catalog_columns` | 자산의 컬럼 1개 | 현재 스냅샷과 이력 분리. 원천에 없는 자산을 삭제 컬럼으로 오판하지 않도록 범위 확인 |
| `catalog_columns_history` | 컬럼의 변경 사건 | 추가·삭제·타입·nullable 변경을 현재 상태와 별도로 보관 |
| `catalog_lineage` | source→destination 관계의 관측 근거 | `observed_at` 날짜 파티션, destination/source 클러스터링, 365일 보관. 쿼리 관계는 날짜·relation 범위를 교체 |
| `catalog_lineage_columns` | 출력 컬럼과 입력 컬럼의 매핑 근거 | 출력 자산·컬럼으로 클러스터링. 입력 NULL과 confidence로 추적 실패를 표현 |
| `catalog_usage_daily` | KST 날짜×논리 자산의 총계 또는 직접 참조된 샤드 상세 | `usage_date` 파티션, 자산 클러스터링, 400일 보관. 총계와 상세를 구분해 집계 |

DDL: [assets](collector/sql/ddl/01_catalog_assets.sql), [columns](collector/sql/ddl/02_catalog_columns.sql), [history](collector/sql/ddl/03_catalog_columns_history.sql), [lineage](collector/sql/ddl/05_catalog_lineage.sql), [column lineage](collector/sql/ddl/12_catalog_lineage_columns.sql), [usage daily](collector/sql/ddl/20_catalog_usage_daily.sql).

## 물리 샤드와 논리 자산

일자별 테이블은 검색·그래프에서 하나의 논리 그룹으로 묶고 실제 물리 테이블과의 연결은 남긴다. [asset_groups.sql](collector/sql/transform/asset_groups.sql)이 이 변환을 담당한다. 예를 들어 `orders_20261101`, `orders_20261102`를 `orders_*`로 탐색하되 컬럼과 근거를 확인할 때는 물리 자산까지 내려간다.

사용량 모델에는 총계(`shard_date IS NULL`)와 직접 참조 샤드 상세가 함께 있다. 두 종류의 행을 그대로 합치면 중복 집계된다. 와일드카드 조회는 실제 읽은 샤드가 모두 드러나지 않으므로 상세 행의 합을 총계로 취급하지 않는다. 뷰도 실행 로그에서 base table로 확장될 수 있어, 사용량으로 뷰의 소비자를 완전히 복원할 수 없다.

## 재실행과 근거 보존

이벤트의 대상 날짜와 자산 스냅샷 날짜는 다르다. [일간 DAG](collector/dag_catalog_daily.py)의 `TARGET_DATE_EXPR`는 data interval을, `SNAPSHOT_DATE_EXPR`는 현재 KST 날짜를 사용한다. 감사 로그는 과거 날짜를 다시 읽을 수 있지만 현재 INFORMATION_SCHEMA를 과거 스키마로 되돌릴 수는 없기 때문이다.

[lineage.sql](collector/sql/transform/lineage.sql)은 `relation='bq_query'`와 KST 대상 날짜로 DELETE 범위를 한정한 뒤 INSERT한다. 다른 원천의 관계와 다른 날짜를 유지하며 같은 범위를 다시 구성한다. 임시 테이블은 원천을 거슬러 최종 관계로 접고, 근거 job과 관측 시각을 남긴다.

이 SQL에는 DELETE와 INSERT를 함께 감싸는 명시적 트랜잭션이 없다. INSERT가 실패하면 해당 범위가 비는 위험이 있어 재실행·행 수 대사가 필요하다. DDL 설명의 초기 `append-only` 문구보다 실제 변환 SQL을 갱신 동작의 기준으로 봤다.

## 관계가 있다는 것과 정확하다는 것

컬럼 매핑은 직접 매핑, `SELECT *` 확장, 이름 매칭 보완, 추적 실패를 구분한다. confidence는 통계적으로 보정된 정답 확률이 아니라 추출 경로의 등급이다. 출처 추적률 88.0%도 NULL이 아닌 출처를 연결한 비율이며 컬럼 관계 정답률이 아니다.

삭제된 자산의 tombstone은 남은 과제다. `last_seen_at`이 있다고 자동으로 현재 존재 여부가 보장되지는 않으며, 전체 유령 자산 정리 완료로 표현하지 않았다.
