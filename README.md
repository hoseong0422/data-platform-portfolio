# data-platform-portfolio

데이터 파이프라인을 구축하고 운영하면서 해결한 문제와 판단 근거를 정리했습니다. 로그 수집과 적재, 배치 운영, 데이터 접근 권한, 사내 AI 도구와 관측 환경을 다룹니다.

각 프로젝트에는 맡은 범위와 검증 결과를 적었습니다. 상태와 수치는 프로젝트별로 명시한 기간과 자료를 기준으로 하며, 진행 중인 전환과 예상 효과는 완료 성과와 구분했습니다.

---

## 구성

프로젝트별 README에서 문제와 구현, 검증 결과를 확인할 수 있습니다. 공개 가능한 코드와 예제 설정은 해당 디렉터리에 함께 두었습니다.

```
data-platform-portfolio/
├─ projects/        # 실제 구현 프로젝트 모음
└─ tools/           # 스크립트 및 보조 도구
```

---

## 주요 프로젝트

### 1. [Streaming Log Pipeline](projects/01-streaming-log-pipeline)

- **GKE → Vector Agent (DaemonSet/File Source) → Kafka → Elasticsearch** 기반 쿠버네티스 환경 로그 파이프라인 (기존 Pub/Sub 제거 및 노드 직접 수집 구조 전환으로 약 60% 비용 절감)
- **VM → Logstash → Kafka → Elasticsearch** 기반 VM 환경 로그 파이프라인

* 로그 유실 99% 이상 감소 (일간 1,000건 → 3건 이내) 및 스파이크성 로그 유실 원천 차단
* 불필요한 GCP Managed 서비스(Pub/Sub, Cloud Logging Sink) 제거로 로깅 비용 약 60% 절감
* Kubernetes Log Source를 File Source로 전환하고 로테이트 파일을 추적해 스파이크 구간의 로그 누락 방지
* App of Apps 관리 영역과 별도로, 미관리 서비스에는 공식 Vector chart를 포함한 Umbrella Helm chart를 구성
* Consumer 서버 수 약 50대 → 5대 축소 및 Inter-Region 네트워크 비용 절감

### 2. [BigQuery 관리](projects/02-bigquery-management)

BigQuery 운영을 위한 **Custom IAM Role 설계, MySQL↔BigQuery 타입 이슈 대응, 운영 관리 SQL 정리**

* Scheduled Query 편집을 위해 Admin 권한을 대체하는 Custom Role 설계
* MySQL → BigQuery 적재 시 타입 불일치 이슈 문서화로 재발 방지
* 미사용 테이블, 샤딩 테이블 점검 SQL로 운영 관리 효율 개선

### 3. [ksqlDB, Kafka Connect PoC](projects/03-ksqldb-kafka-connect-poc)

**ksqlDB와 Kafka Connect**로 초 단위 이상 탐지와 알림 전송을 검증했습니다.

* 노후화된 공식 Helm Chart 대신 PoC용 차트를 직접 작성해 배포
* 최소 1분 주기 알림을 초 단위로 줄일 수 있는지 확인

### 4. [Redash 오픈소스 커스터마이징](projects/04-security-redash-export-control)

Redash Backend, Frontend 코드 수정

* 개인정보 테이블 Export 차단 기능 구현
* 보안, 컴플라이언스 요구사항을 코드 레벨에서 해결

### 5. [Airflow + Embulk ETL Migration](projects/05-airflow-embulk-migration)

Jenkins 기반 배치 작업을 **Airflow(KubernetesPodOperator)**로 마이그레이션

* 배치 파이프라인 표준화
* 운영 안정성 및 확장성 개선

### 6. [비개발자용 데이터 접근 플랫폼과 사내 MCP](projects/06-ax)

분석 전용 BigQuery 프로젝트와 그룹 기반 권한을 설계하고, Claude에서 데이터와 문서를 사용하는 MCP 서버 5종을 운영했습니다.

* 비개발 12개 그룹의 운영 프로젝트 BigQuery 롤 29건 회수
* 데이터셋 36개를 그룹 33개로 관리하고 권한 현황 문서 자동 생성
* 감사 로그와 BigQuery JOBS를 96.2% 매칭해 사용자별 실행과 과금 스캔량 분석
* 비용 하드 한도는 미적용 상태이며 dry-run과 한도 초과 표시까지 구현

### 7. [LiteLLM on GKE, Cloud SQL 마이그레이션과 DB Connection 안정화](projects/07-litellm-cloudsql-migration)

프로젝트 단위에 머물던 Gemini API 사용 정보를 팀, 기능 단위로 관리하기 위해 LiteLLM을 GKE에 배포했습니다. 이후 Cloud SQL 이전, PgBouncer, KEDA, Cloud Armor, IAP 접근 경계와 멀티 리전 fallback을 운영 과제로 확장했습니다.

* 팀, 기능별 Virtual Key와 개발 30일, 운영 1년 수명 정책으로 비용과 책임 단위 분리
* Prisma migration과 데이터 이관을 컷오버 하루 전에 수행해 실제 전환 구간에서 DB 복원 작업 제거
* PgBouncer 도입으로 최대 100개인 Cloud SQL 연결을 40개 미만으로 유지

### 8. [Discovery MCP - 데이터 카탈로그와 리니지](projects/08-discovery-mcp)

BigQuery 6개 프로젝트, MySQL 17개 DB와 로그 파이프라인을 수집해 데이터의 출처와 사용처를 Claude에서 탐색하도록 만들었습니다.

* 기본 프로젝트 보정과 90일 재적재로 컬럼 출처 추적률 20.9% → 88.0%
* 중단된 로그 파이프라인 4개 발견, 일부 오류 수정과 리소스 정리
* 미사용 예약쿼리 후보 38개 확인. 담당자 확인과 정리는 후속 과제
* 카탈로그와 MCP 배포 완료, 수집 범위와 데이터 품질 개선 진행 중

### 9. [Claude Metric Monitoring, Signal to Seat Decision](projects/09-claude-metric-monitoring)

Claude Code와 claude.ai의 사용 흔적을 OpenTelemetry, ClickHouse, BigQuery Mart로 모아 좌석 배정과 사용 정책을 검토할 수 있는 모니터링 환경 구축

* Claude Code, Chat, Delivery 신호를 익명 집계하고 HOT/COLD/Mart 수명주기로 분리
* Premium 상향 후보 기준을 단일 중앙값에서 사용 강도, 지속성 상위 25% 경계값을 함께 충족하는 방식으로 바꿔 과다한 후보군을 관리자 검토 가능한 규모로 축소
* 메모리 한도, UTC/KST 기준, PII, 원문 로깅 경계를 운영 이슈로 기록하고 검증 가능한 형태로 관리

### 10. [Logstash에서 Kafka Connect로 로그 적재 이관](projects/10-logstash-kafka-connect-migration)

VM에 흩어진 적재 설정을 GKE와 GitOps로 옮기고 기존 데이터 형식을 맞췄습니다.

* 사내 SMT 개발과 테스트 685개, 최대 토픽 549만 건 병행 대조
* 7개 장애 시험에서 유실 0, 저장소 문서 중복 0 확인
* dev 파이프라인 173개와 운영 BigQuery 스트리밍 전환 완료
* 운영 ES 본 전환 진행 중. VM 철거와 예상 비용 절감은 완료 성과에서 제외

### 11. [ClickStack과 OpenTelemetry로 데이터 플랫폼 관측 통합](projects/11-observability-platform)

Kubernetes와 VM 27대의 로그, 메트릭, 이벤트를 모으고 수집 품질과 저장소 장애를 개선했습니다.

* 운영 ClickStack 컷오버와 dev의 ArgoCD 관리 이전 완료
* 로그 이중 수집 제거, ClickHouse 메모리 초과와 TTL 삭제 실패 원인 분석 및 조치
* 대시보드 8개와 알림 37개, 인계 문서 구성(2026-11-27 기준)
* 구 스택 철거는 완료 여부 미확인, 일부 VM 감시와 운영 설정 정리는 남은 과제

### 12. [Airflow 3 이관과 배치 태스크 리소스 조정](projects/12-airflow3-migration)

Airflow 2.11의 활성 DAG 63개를 옮기고 배치 리소스와 대기 병목을 분석했습니다.

* 신규 2개를 포함해 활성 DAG 65개로 전환, 이후 48시간 failed 0건
* 성공 상태의 0행 적재 등 버전 변경 문제를 수정하고 2.11 환경 철거
* 09-15와 09-16 비교에서 node-hours 약 10% 감소, 태스크/node-hour 약 37% 증가
* 대용량 XCom과 유지보수 중 중복 적재 방지는 후속 과제

### 13. [PR 변경 이유를 기록하고 검색하는 개발 맥락 플랫폼](projects/13-development-context)

머지된 PR의 변경 이유와 결정 이력을 기록하고 동료와 AI 에이전트가 MCP로 검색하는 플랫폼을 설계하고 운영했습니다.

* 세션 단위 PoC를 PR 단위로 재설계하고 수집, 맥락 생성, 검색 UI와 MCP 구현
* 근거 부족 상태와 출처를 표시하고 작성자가 보강할 수 있는 흐름 구성
* 맥락 66건, 질의 25개 평가에서 Recall@5 0.96 유지, MRR 0.92에서 0.94로 개선
* 개인 동의 기반 발췌, 마스킹, 회사 계정 인증과 보관 기한 적용
* 12월 8일 기준 PR 맥락 534건, 실제 이용자 2명. 총 조회 1,589건 중 일괄 호출 923건을 제외한 666건 기록
* 서비스 운영과 Orca 플러그인 로컬 PoC를 구분. 팀 배포와 백업은 완료 범위에서 제외

---

## 정량적 성과

| 구분                | Before       | After            | 성과               |
| ----------------- | ------------ | ---------------- | ---------------- |
| 로그 유실             | 일 1,000건 이상  | 일 3건 이내          | 99% 이상 감소        |
| Logstash Consumer | 약 50대          | 5대               | 컴퓨팅 리소스 약 60% 절감 |
| 네트워크 비용           | Cross-Region | Same Region      | 약 80% 이상 절감      |
| 자산 수집 공수          | 16시간         | 2시간              | 약 85% 절감         |
| BigQuery 비용       | 온디맨드 단가 인상   | Storage Model 전환 | 약 25% 비용 인상 방어   |
| Cloud SQL 연결      | 최대 100개 도달    | 40개 미만           | PgBouncer로 안정화    |
| Premium 상향 후보   | 중앙값 기준 과다 추천 | 강도, 지속성 상위 25% 기준 소수 후보 | 좌석 검토 신호 정밀화 |
| 컬럼 출처 추적률 | 20.9% | 88.0% | 기본 프로젝트 보정과 90일 재적재 |
| 운영 프로젝트 권한 | 비개발 그룹에 직접 부여 | 롤 29건 회수 | 분석 프로젝트와 그룹 ACL로 전환 |
| 배치 처리량 | 13.9 태스크/node-hour | 19.1 태스크/node-hour | 약 37% 증가, 09-15와 09-16 비교 |
| 배치 node-hours | 27.7 | 25.0 | 약 10% 감소, 위와 같은 날짜 비교 |

최근 프로젝트의 수치는 문서에 적은 검증 기간과 범위의 결과입니다. Kafka Connect 예상 절감액과 아직 정리하지 않은 예약쿼리의 비용은 이 표에 포함하지 않았습니다.

---

## 설명을 뒷받침하는 코드

2026-12-13에 제공된 비식별화 소스에서 구현과 회귀 테스트를 선별했습니다. 운영에서 측정한 수치, 공개 코드로 확인할 설계, 설명을 위해 재작성한 예시를 구분했습니다.

| 프로젝트 | 코드에서 검토할 내용 |
| --- | --- |
| [Kafka Connect 이관](projects/10-logstash-kafka-connect-migration) | Java SMT, Logstash 출력 픽스처, 설정 lint, DLQ 진단, 운영 Helm 차트 |
| [Discovery](projects/08-discovery-mcp) | 카탈로그 DDL과 변환, [행 단위·논리 키·재처리 계약](projects/08-discovery-mcp/MODELING.md), 수집 파서, MCP 조회 |
| [데이터 접근 플랫폼](projects/06-ax) | BigQuery 참조 검사, 문서 접근 정책, OAuth·감사 로그, 가짜 API 기반 테스트 |
| [관측 플랫폼](projects/11-observability-platform) | JMX 설정과 저장소 장애 진단 SQL 예시 |
| [Airflow 3 이관](projects/12-airflow3-migration) | 태스크 리소스·Pool·노드 배치 정책과 버전 호환 코드 |
| [개발 맥락 플랫폼](projects/13-development-context) | PR 근거 추출, SQLite 모델과 검색, 발췌 정책, MCP·UI·테스트 |

[근거의 범위와 검증 방법](tools/portfolio-evidence/README.md)을 함께 정리했습니다. 실제 운영 로그·대화·계정·자격증명과 전체 배포 환경은 포함하지 않았습니다.

---

## 다이어그램

아키텍처는 [stack-diagram으로 만든 다이어그램](tools/diagrams/README.md)으로 정리했습니다. 각 프로젝트에 라이트/다크 이미지와 HTML 원본을 함께 두었습니다.

## 사용 기술

* **Cloud**: GCP(GKE, Pub/Sub, BigQuery, GCS, Cloud Build), AWS
* **Streaming / Log**: Kafka, Kafka Connect, Java SMT, Vector, Fluent-Bit, Logstash, Elasticsearch, Kibana
* **Data / ETL**: Airflow, Embulk, BigQuery, PostgreSQL, Cloud SQL, PgBouncer, SQLite(WAL, FTS5)
* **Kubernetes / DevOps**: Helm, ArgoCD, Argo Rollouts, KEDA, GitOps, Terraform
* **AI / AX**: Claude Team Plan, MCP (Model Context Protocol), MCP Apps, LiteLLM Proxy
* **Development Context**: Claude API, FastAPI, GitHub REST API, Slack Bolt, BM25
* **Observability / Analytics**: OpenTelemetry, ClickHouse, HyperDX, GCS Parquet, BigQuery Mart, Looker
* **AI Platform Operations**: KEDA, Cloud Armor, IAP, PgBouncer, Multi-region fallback
* **Language**: Python, Java, SQL, Shell, Google Apps Script

---

## 작업에서 중요하게 보는 것

* 전환 전후의 데이터와 실패 경로를 직접 대조합니다.
* 처리량, 메모리, 대기 시간을 나눠 보고 병목에 맞게 설정을 바꿉니다.
* 구현한 기능과 함께 운영 절차, 복구 방법, 남은 제약을 기록합니다.

---

> 실제 업무 경험을 바탕으로 작성했습니다. 내부 식별자와 민감한 데이터는 제거하거나 예제로 바꿨습니다.
