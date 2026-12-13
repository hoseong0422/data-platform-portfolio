# Logstash에서 Kafka Connect로 로그 적재 이관

## 개요

VM 5대에 흩어진 Logstash 파이프라인을 GKE의 Kafka Connect로 옮기는 프로젝트입니다. 수백 개 설정을 GitOps로 관리하고, 기존 데이터 형식을 유지하면서 실패 레코드를 추적하고 복구하는 데 초점을 맞췄습니다.

- 기간: 2026-09~12
- 역할: 기술 선정, 전환 설계, Java SMT 개발, 병행 적재 대조, 장애 시험, 전환 실행과 운영 기준 수립
- 상태: dev 이관과 운영 BigQuery 스트리밍 전환 완료, 운영 Elasticsearch 본 전환 진행 중
- 상태 기준: 2026-12-02 정리 자료. 이후 운영 전환 완료 여부는 반영하지 않았습니다.

기존 [VM 로그 파이프라인 개선](../01-streaming-log-pipeline/VM) 이후의 작업이며, [실시간 이상 탐지 PoC](../03-ksqldb-kafka-connect-poc)와는 별도의 운영 이관 사례입니다.

## 문제

이관 전 Logstash 파이프라인은 370개였고 구독 토픽은 308개였습니다. 초당 유입은 약 4,260~4,440건이었지만 토픽 255개는 초당 1건 미만이었습니다. 처리량을 높이기보다 소량 파이프라인의 설정과 실패 처리를 통일하는 일이 필요했습니다.

Logstash 버전도 섞여 있어 timestamp 정밀도가 달랐습니다. 필터가 있는 파이프라인 47개 중 39개는 같은 날짜 필터 코드를 복사해 사용했고, 자정을 넘겨 처리한 전날 레코드를 버리는 문제가 있었습니다. 매핑 충돌 같은 실패는 DLQ 없이 로그에만 남거나 버려졌습니다.

## 기술 선택과 구현

### 기존 운영 자산을 기준으로 Kafka Connect 선택

Vector도 검토했지만, 이미 운영 중인 Connect 클러스터와 ES sink, BigQuery 전환 절차를 활용할 수 있었습니다. 반복되는 필터는 소수의 SMT로 옮길 수 있어 Kafka Connect를 선택했습니다. 변환 종류가 계속 늘거나 Java SMT 유지보수가 어려워지면 다시 검토한다는 조건도 결정 기록에 남겼습니다.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/diagrams/connect-migration-dark.png">
  <img src="../../assets/diagrams/connect-migration.png" alt="Kafka Connect 적재와 DLQ, 수동 복구, GitOps 배포 구조">
</picture>

[다이어그램 HTML 원본](../../assets/diagrams/connect-migration.html)

### Logstash 출력과 직접 대조한 SMT

timestamp 생성, 날짜 필터, 필드 기본값과 타입 변환, 조건부 적용, 레코드/필드 제거, DLQ 재처리를 구현했습니다. SMT 테스트는 총 685개이며 공식 Logstash 이미지의 실제 출력과 대조했습니다.

- timestamp 정밀도와 파싱 실패 시 원본 보존 방식을 재현했습니다.
- 날짜 필터가 현재 시각에 의존하지 않도록 해 재처리 시에도 같은 결과를 내도록 했습니다.
- 누락된 기본값과 boolean 변환 차이는 병행 적재에서 찾아 수정했습니다.
- DLQ 헤더의 원래 topic, partition, offset을 복원해 같은 문서 ID로 재적재하도록 했습니다.

### 설정 검사와 실패 처리

커넥터 이름, 목적지 매핑, 파티션 설정을 검사하는 Python lint를 만들었습니다. 서비스별로 릴리스를 분리하고 내부 토픽과 consumer group을 명시해 클러스터가 의도치 않게 합쳐지지 않도록 했습니다.

매핑 충돌은 DLQ에 보존하고 오류 종류별로 알림을 나눴습니다. 오류 감지는 자동화했지만 재처리는 원인을 수정한 뒤 사람이 실행하도록 정했습니다. 잘못된 데이터를 반복해서 넣거나 DLQ를 폭증시키는 일을 피하기 위한 선택이었습니다.

## 검증과 운영 문제 해결

| 검증 | 범위와 결과 |
| --- | --- |
| 병행 적재 | 최대 토픽 5,496,449건에서 Kafka와 Connect 건수 일치, 필터 유형 13쌍 106,827건 일치 |
| 형식 대조 | 기본값과 boolean 차이를 수정한 뒤 후속 표본에서 불일치 0 |
| 장애 시험 | ES 429, 불가용, 일부 bulk 실패, 워커 강제 종료, 리밸런스, 오프셋 되감기, 운영 파드 삭제 등 7개 시나리오에서 유실 0, 저장소 문서 중복 0 |
| BigQuery 전환 경계 | 1,800건에서 누락 0, 중복 0. 적재 공백 약 5분 동안 원천 로그는 Kafka에 보존 |
| DLQ 대조 | 24시간 매핑 충돌 996건과 DLQ 996건이 일치, 중복 0 |

워커 강제 종료 시험에서는 REST 상태가 RUNNING인데 약 300초 동안 처리가 멈추는 현상을 찾았습니다. 리밸런스 지연 기본값을 확인해 60초로 줄였습니다. 상태 표시만으로 처리 정상 여부를 판단할 수 없다는 점도 운영 기준에 반영했습니다.

BigQuery에서는 자정의 테이블 생성 지연이 poll timeout과 리밸런스로 이어져 813행이 중복됐습니다. 일자 테이블 사전 생성과 쓰기 재시도를 적용했습니다. `insertId` 기반 중복 제거에는 한계가 있어 하류의 중복 제거는 계속 필요하다고 정리했습니다.

ES 날짜 매핑 충돌은 템플릿 수정, reindex, alias 교체 후 DLQ 2,442건을 재적재해 복구했습니다. 기존 파이프라인에서 버려지던 레코드를 원인 확인 후 복원할 수 있게 된 사례입니다.

## 완료한 범위와 진행 중인 작업

| 구분 | 상태 |
| --- | --- |
| dev | 10개 클러스터, 파이프라인 173개 이관 완료 |
| 운영 BigQuery | 리워드와 취소 로그 스트리밍 전환 완료 |
| 운영 Elasticsearch | 시범 커넥터 65개 병행 적재, 본 전환 진행 중 |
| 운영 전환 절차 | 저유입 서비스부터 옮기는 5개 웨이브와 오프셋 인계, 대사, 롤백 절차 수립 |
| VM 철거 | 운영 전환 검증 후 수행할 단계. 완료 성과에 포함하지 않음 |

전환은 기존 consumer group이 비었는지 확인한 뒤 오프셋을 새 그룹에 옮기는 방식으로 진행했습니다. 롤백도 같은 방식으로 Logstash에 오프셋을 되돌리도록 문서화했습니다.

전용 노드풀과 기존 VM 비용을 비교한 예상 순절감액은 월 약 $236~360입니다. VM 철거와 공용 노드풀 축소를 전제로 한 산정치이며 실제 청구 비용 절감으로 집계하지 않았습니다.

## 공개 코드와 검토 순서

| 설명한 판단 | 구현·테스트 근거 |
| --- | --- |
| Logstash와 형식 호환, 시계에 의존하지 않는 재처리 | [SMT 9개 모듈과 테스트](smt/README.md) |
| 같은 목적지 커넥터의 설정 일치 | [lint와 합성 DLQ 진단 테스트](tools/README.md) |
| ConfigMap 변경 감지와 커넥터 등록 Job | [운영 Helm 차트](helm/kafka-connect/README.md) |
| 자정 테이블 생성 지연 대응 | [BigQuery 사전 생성 CronJob](helm/kafka-connect/templates/cronjob-bq-precreate.yaml) |
| DLQ의 원래 좌표와 문서 ID 복원 | [DlqReplay](smt/dlq-replay/src/main/java/com/example/kafka/connect/smt/DlqReplay.java) |

운영 당시 테스트 685개와 공개 스냅샷의 실행 수는 다르다. 후속 모듈도 포함돼 있으며, 빠진 업무 로그를 읽던 체인 테스트는 합성 입력으로 대체했다. 사내 릴리스 해석기에 의존하는 DLQ 실행 래퍼는 제외했다. 장애 시험의 ‘저장소 문서 중복 0’은 같은 ID로 덮어쓴 결과이며, 전체 파이프라인의 exactly-once 보장을 의미하지 않는다.

## 사용 기술

Kafka Connect, Java, JUnit, Elasticsearch, BigQuery, GCS, GKE, Helm, ArgoCD, Workload Identity, OpenTelemetry JMX, ClickStack, Python, Docker Compose

> 내부 서비스명과 리소스 식별자는 일반화했습니다. 유실과 중복 수치는 위에 적은 검증 범위의 결과입니다.
