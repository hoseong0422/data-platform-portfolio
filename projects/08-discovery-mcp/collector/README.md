# 카탈로그 수집과 리니지 변환 코드

Airflow 수집 DAG, 파서, SQL의 비식별화본이다. 프로젝트·DB·서비스 매핑은 예시이며 운영 데이터나 자격증명은 포함하지 않는다.

| 근거 | 코드 |
| --- | --- |
| BigQuery·적재 설정 수집 순서와 실패 경계 | [일간 DAG](dag_catalog_daily.py), [MySQL DAG](dag_mysql_schema_daily.py) |
| 현재 자산·컬럼 이력·사용량·리니지 모델 | [DDL](sql/ddl) |
| 실행 프로젝트로 2-part 참조 보정, 컬럼 추적 신뢰도, 파서 시간 제한 | [sqlglot_lineage.py](parsers/sqlglot_lineage.py) |
| 쿼리 로그에 드러나지 않는 뷰의 정적 리니지 | [view_lineage.py](parsers/view_lineage.py) |
| 날짜 샤드 그룹화 | [asset_groups.sql](sql/transform/asset_groups.sql) |
| 날짜·relation 범위 재적재와 임시 테이블 접기 | [lineage.sql](sql/transform/lineage.sql) |
| 컬럼 변경 알림과 출력 크기 제한 | [notify_catalog_changes.py](scripts/notify_catalog_changes.py) |

원본의 사내 `classes.airflow_compat`, Slack 콜백, 서비스별 `config/`와 VM 수집기는 제외돼 있다. 이 디렉터리만 Airflow에 복사해 실행하는 배포 패키지가 아니다. DAG 안의 SQL 경로도 원본 배포 구조를 전제로 하며, 실제 통합에는 경로와 연결 설정을 맞춰야 한다.

첨부 코드에서는 DDL 파일 23개를 확인했다(번호 06 없음). 정리 문서의 ‘24개’는 운영 설명이며 공개 파일 수로 사용하지 않는다. 재실행 시 삭제 범위가 한정돼 있어도 실패 시 전체 원자성을 보장하는 것은 아니므로 실행 성공과 데이터 대사를 함께 확인해야 한다.
