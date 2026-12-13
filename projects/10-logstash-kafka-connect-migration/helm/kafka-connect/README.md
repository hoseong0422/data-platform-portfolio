# Kafka Connect 운영 차트의 공개 예시

PoC 차트에 커넥터 등록 Job, BigQuery 일자 테이블 사전 생성, JMX, PDB를 추가한 구조다. 기본값은 예시 브로커와 단일 릴리스용 내부 토픽을 사용한다.

| 코드 | 확인할 내용 |
| --- | --- |
| [connectors.yaml](templates/connectors.yaml) | 설정 ConfigMap과 일반 Job, sync wave, 변경 checksum, Job과 워커의 selector 분리 |
| [cronjob-bq-precreate.yaml](templates/cronjob-bq-precreate.yaml) | 자정 이전 일자 테이블 사전 생성 |
| [deployment.yaml](templates/deployment.yaml) | 워커 그룹과 내부 토픽 분리, JMX 주입 |
| [configmap-jmx-exporter.yaml](templates/configmap-jmx-exporter.yaml) | Connect·JVM 관측 설정 |
| [pdb.yaml](templates/pdb.yaml) | 노드 유지보수 시 가용성 조건 |

```sh
helm lint .
helm template example-connect .
# 등록 Job·사전 생성·JMX·PDB 선택 기능까지 검토
helm template example-connect . -f examples/values.yaml
```

실제 배포에는 Kafka, 목적지 저장소, 자격증명과 sink·SMT 플러그인이 필요하다. 기본 이미지는 공개 Connect 이미지이며 사내 SMT를 포함하지 않는다. 여러 릴리스를 띄우면 `env.groupId`, `configStorageTopic`, `offsetStorageTopic`, `statusStorageTopic`을 각각 구분해야 한다. 렌더 검증은 데이터 유실이나 런타임 가용성 검증과 다르다.
