# Airflow 이관의 코드 근거

제공된 비식별화 스냅샷에서 다음 두 파일을 선별했다.

| 파일 | 확인할 설계 |
| --- | --- |
| [embulk_k8s_task_factory.py](embulk_k8s_task_factory.py) | job별 requests, 최소 limits, `db_normal`/`db_high` Pool 라우팅, nodeSelector·toleration, 이미지 Variable의 실행 시점 템플릿 평가 |
| [airflow_compat.py](airflow_compat.py) | 2/3 버전별 import 중앙화와 호환 계층 |

Factory는 제공 자료의 원본 main 스냅샷, 호환 계층은 백필 검토 스냅샷이다. 동일 커밋에서 추출한 실행 패키지가 아니다. 사내 `schema_select`, `gcs_archive`, 연결 정보와 DAG별 설정은 포함하지 않았다.

코드가 증명하는 것은 배치 정책과 구현이다. DAG 65개 전환, 48시간 failed 0, 처리량 37% 개선은 별도 운영 기록에서 확인한 결과이며 두 파일만으로 재현할 수 없다. Airflow를 설치하거나 운영 배치를 실행하는 검증은 수행하지 않는다.
