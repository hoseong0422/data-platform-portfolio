# Airflow 3 이관과 배치 태스크 리소스 조정

## 개요

Airflow 2.11과 3를 병행 운영한 뒤 활성 DAG 63개를 옮기고 기존 환경을 철거했습니다. 이관 과정에서 성공 상태로 끝나는 0행 적재를 찾아 수정했고, 배치 태스크의 메모리 요청과 Pool, 시간대별 노드풀 오토스케일을 함께 조정했습니다.

- 기간: 2026-07~12, 운영 전환은 09월, 2.11 철거는 10월
- 역할: 이관 설계와 실행, 버전 변경 검증, DAG의 전용 노드 배치와 리소스 표준화, 용량 분석, 오토스케일 재설계, 모니터링
- 협업 범위: GKE 노드풀의 Terraform 생성은 DevOps가, 3.4.0과 dbt 이미지 작업은 다른 팀원이 담당했습니다.
- 상태: Airflow 3 전환과 2.11 철거 완료, 재적재와 운영 안정화 과제는 일부 남음
- 상태 기준: 2026-12-02 정리 자료

이전에 구축한 [Airflow + Embulk 배치 구조](../05-airflow-embulk-migration)를 운영하면서 진행한 후속 작업입니다.

## 구성

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/diagrams/airflow3-runtime-dark.png">
  <img src="../../assets/diagrams/airflow3-runtime.png" alt="Airflow 3의 공용 worker와 전용 Embulk 노드풀, 시간대별 용량 제어">
</picture>

[다이어그램 HTML 원본](../../assets/diagrams/airflow3-runtime.html)

## 문제

기존 환경은 KubernetesExecutor와 KubernetesPodOperator로 약 440개 Embulk job을 실행했습니다. 야간에 배치가 몰렸고 태스크가 서비스 공용 노드에서 실행돼 다른 워크로드와 자원을 다퉜습니다. 일부 worker는 메모리 압박으로 축출됐습니다.

태스크의 requests는 고정하고 limits만 job 설정을 따르는 구조여서 스케줄러가 보는 수요도 실제와 달랐습니다. Airflow 메이저 버전 이관과 함께 배치 리소스 모델을 정리할 필요가 있었습니다.

## 이관과 검증

### 서비스별로 나눠 전환

Airflow 2.11과 3를 별도 네임스페이스에서 운영했습니다. 초기에는 새 환경의 출력을 테스트 데이터셋으로 보내 대조하고, 이후 DAG pause/unpause로 서비스별 실행 주체를 바꿨습니다.

전환 전 DAG 목록을 맞춰 누락 대상을 확인했습니다. 09-17에 기존 활성 DAG 63개를 모두 pause하고, 새 DAG 2개를 포함한 Airflow 3 활성 DAG 65개의 import 오류가 없는지 확인했습니다. 이후 48시간 동안 success 1,970건, skipped 163건, failed 0건을 확인했습니다.

10월에는 2.11 네임스페이스와 차트, values 3,147줄을 제거했습니다. 서비스 계정 키도 Workload Identity로 전환했습니다.

### 성공 상태만으로는 잡히지 않는 오류

| 문제 | 영향과 대응 |
| --- | --- |
| data interval 생성 기본값 변경 | interval 길이가 0이 되어 `>= X AND < X` 쿼리가 성공 상태로 0행을 적재. 첫 scheduled run 9건을 확인하고 옵션을 명시 |
| run_id 날짜 기준 혼동 | 재적재 run을 잘못 골라 append 테이블 15개 파티션에 중복 발생. BigQuery 타임트래블로 복구하고 Rendered Template 확인 절차 추가 |
| V1Pod 직렬화 실패 | DAG 기본 인자의 executor_config가 상세 API 500을 유발. 태스크 단위로 이동 |
| ArgoCD prune | 렌더에서 빠진 Secret이 삭제돼 7분 장애 발생. Secret 복구와 Prune=false 적용. 재시도가 흡수해 태스크 실패는 0건 |

버전 승격 전에는 운영 이미지로 DAG를 파싱했습니다. 3.3.1 검증에서는 DAG 파일 62개를 모두 파싱하고 DAG 안의 SQL 552개 렌더 결과가 같은지 대조했습니다. pandas 변경으로 생긴 Sheets 업로드 오류도 이 과정에서 수정했습니다.

## 리소스와 대기 시간 분석

### 전용 노드풀 배치와 메모리 요청 조정

Embulk 태스크에 nodeSelector와 toleration을 적용하고 requests를 job 설정값에 맞췄습니다. 무거운 PythonOperator는 별도 pod_override를 적용했습니다. 일반 worker는 공용 노드에 두고 Embulk만 전용 풀로 보내는 구성을 실제 파드 배치로 확인했습니다.

리사이징 전 15일의 태스크 9,835건과 FailedScheduling 이벤트 20,000건을 분석했습니다. 스케줄 실패의 99.2%가 메모리 부족이었습니다. highcpu 노드의 CPU가 남아도 메모리 때문에 태스크를 더 올릴 수 없었습니다.

메모리 2Gi 초과 job 83개 중 77개는 실측 peak가 모두 1,211MiB 이하였습니다. 이를 기준으로 요청량을 낮춰 노드를 바꾸기 전에 기존 자원 안에서 배치를 개선했습니다.

### Pool 대기와 노드 대기를 분리

태스크가 슬롯을 기다리는 시간과 파드 생성 후 실행까지의 시간을 따로 측정했습니다. 분석 구간의 하루 합계는 Pool 대기 2.8시간, 노드 대기 1.3시간이었습니다. 새벽에는 노드 메모리가 남아도 Pool이 포화되는 구간이 있어 Pool 슬롯과 parallelism을 함께 조정했습니다.

노드풀은 CronJob으로 시간대별 오토스케일 최소/최대값을 바꾸도록 재설계했습니다. 야간 시작에는 최소 노드를 확보하고, 수요가 줄면 자동 축소하도록 했습니다. 상한에 막힌 시간대와 Pool에 막힌 시간대를 구분해 조정 근거로 삼았습니다.

## 확인한 결과

| 항목 | 변경 전 | 변경 후 | 비교 범위 |
| --- | --- | --- | --- |
| DAG 전환 | 2.11 활성 63개 | 3 활성 65개, 누락 0 | 신규 2개 포함 |
| 처리량 | 13.9 태스크/node-hour | 19.1, 약 37% 증가 | 09-15와 09-16 |
| node-hours | 27.7 | 25.0, 약 10% 감소 | 09-15와 09-16 |
| 대표 DAG 완료 시각 | 05:14 | 05:13 | 위 리사이징 전후 |
| dag-processor CPU | 979m | 192m | 처리 주기 30초 → 300초 조정 |
| db_normal Pool 포화 시간 | 21.5분 | 6.0분 | 09-18과 09-21 관측 |

09-18 첫 전부하 야간의 node-hours는 19.7이었습니다. 원자료에는 이 값의 감소율이 25%로 적혀 있지만, 함께 기재된 기준값 27.7과 계산이 맞지 않아 여기서는 절감률로 사용하지 않았습니다. 위 10%와 37%도 특정 날짜의 비교이며 장기 평균이나 청구 비용 절감률이 아닙니다.

Pool 증설 수치는 분석 보고서에 기록된 결과입니다. 일부 인계 자료와 적용 상태가 달라 현재 설정값으로 단정하지 않았습니다.

## 남은 작업

- 대용량 XCom은 반환값 때문에 OOM이 발생해 원복했습니다. 본문을 GCS에 저장하고 URI만 전달하는 방식은 제안 단계입니다.
- GKE 유지보수 중 중복 적재가 발생한 이력이 있어 append 적재의 멱등성을 보완해야 합니다.
- MySQL socket timeout 단축과 일부 DAG 실행 시각 변경은 권고 상태입니다.
- scheduler, triggerer, api-server의 추가 리소스 조정이 남아 있습니다.

## 배치 정책의 코드 근거

[Embulk 태스크 Factory와 2/3 호환 import](code/README.md)를 공개했습니다. job별 requests·limits, 일반/고용량 Pool 라우팅, 노드 선택과 toleration을 확인할 수 있습니다. Factory는 이미지 설정을 DAG 파싱 때마다 DB에서 읽지 않고 실행 시점 Jinja 템플릿으로 평가합니다.

이 두 파일은 서로 다른 검토 스냅샷에서 선별한 근거이며 완성된 Airflow 배포 패키지가 아닙니다. 전환 당시 상태, 노드 사용량과 SQL 렌더 대사는 별도 운영 기록에 근거합니다. 현재 운영 설정값이나 비용 절감률을 코드만으로 재측정한 것으로 표현하지 않았습니다.

## 사용 기술

Airflow 3, KubernetesExecutor, KubernetesPodOperator, Embulk, BigQuery, GKE, Helm, ArgoCD, Workload Identity, Python, sqlglot, StatsD, OpenTelemetry, ClickStack

> 본인 담당과 협업 범위를 구분하고, 운영 중 발생한 오류와 복구도 함께 기록했습니다. 내부 DAG ID와 리소스 식별자는 일반화했습니다.
