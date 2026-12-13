# 비개발자용 데이터 접근 플랫폼과 사내 MCP

## 개요

Claude Team Plan을 사내 공식 AI 도구로 도입하고, 비개발자가 승인된 데이터와 문서를 사용할 수 있도록 분석 전용 BigQuery 프로젝트와 사내 MCP를 구축했습니다. 도구를 연결하는 작업과 함께 과다 권한 회수, 그룹별 접근 관리, 감사 로그 수집을 진행했습니다.

- 기간: 2026-06~12
- 역할: 권한 모델 설계, 데이터셋 권한 관리 도구 개발, MCP 서버 5종 개발과 운영, 감사 로그 파이프라인 구축, 사용량과 비용 분석
- 협업 범위: 그룹과 프로젝트 IAM은 DevOps의 Terraform으로, 데이터셋 ACL은 데이터 쪽 도구로 관리
- 상태: 분석 프로젝트와 MCP 운영 중. 비용 제한 정책과 일부 권한 정리는 후속 과제로 남음
- 상태 기준: 2026-12-02 정리 자료, 권한 현황은 11-17 기준

LLM API의 키와 호출 비용을 관리한 [LiteLLM](../07-litellm-cloudsql-migration), 카탈로그 수집과 리니지를 다룬 [Discovery](../08-discovery-mcp)는 별도 문서에서 설명합니다.

## 문제

비개발자가 운영 BigQuery 프로젝트에서 직접 쿼리를 실행하고 있었습니다. 프로젝트 수준의 롤과 데이터셋 ACL이 넓게 열려 있어 데이터셋을 나눠도 접근 범위가 충분히 제한되지 않았습니다. 개인 계정에 부여된 권한도 흩어져 있었습니다.

AI 도구를 연결할 때는 사용자가 볼 수 있는 모든 문서를 그대로 노출하기 어려웠습니다. 허용된 공유 드라이브와 데이터셋 안에서만 동작하고, 누가 무엇을 조회하거나 수정했는지 기록하는 경로가 필요했습니다.

## 구성

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/diagrams/data-access-platform-dark.png">
  <img src="../../assets/diagrams/data-access-platform.png" alt="그룹 권한과 MCP를 통한 승인 데이터, 문서 접근 구조">
</picture>

[다이어그램 HTML 원본](../../assets/diagrams/data-access-platform.html)

## 권한 모델과 전환

### 프로젝트 권한과 데이터셋 권한 분리

| 범위 | 관리 방식 | 부여하는 권한 |
| --- | --- | --- |
| 프로젝트 | 그룹과 IAM을 IaC로 관리 | 쿼리 실행과 예약쿼리 생성에 필요한 기본 권한 |
| 데이터셋 | ACL 관리 도구 | 조회용 dataViewer 또는 쓰기용 조직 커스텀 롤 |

쓰기용 커스텀 롤은 dataEditor에서 데이터셋 생성 등 불필요한 권한을 뺀 39개 권한으로 구성했습니다. 이 롤은 데이터셋 ACL에만 부여하도록 정했습니다. 같은 롤을 프로젝트에 붙이면 모든 데이터셋에 쓰기 권한이 열리기 때문입니다.

ACL 변경 도구는 현재 값을 읽고 필요한 항목만 바꾸도록 만들었습니다. 변경 전후를 백업하고 그룹 이름 규칙과 데이터셋별 최대 권한을 확인합니다. 실제 GCP 권한과 그룹 정의를 합쳐 현황 문서도 자동 생성했습니다.

### 운영 데이터는 승인된 뷰로 노출

분석 전용 프로젝트에 개인정보와 자격증명 컬럼을 제외한 뷰를 만들었습니다. 개별 뷰 인가 93건은 authorized dataset 13건으로 바꿔 이후 뷰를 추가할 때 반복하던 ACL 작업을 줄였습니다.

Looker Studio와 Connected Sheets 사용 경로를 확인해 전환을 안내한 뒤, 11-10에 비개발 12개 그룹의 운영 프로젝트 BigQuery 롤 29건을 회수했습니다. 11-17 현황에서는 분석 프로젝트의 데이터셋 36개를 그룹 33개로 관리하고 있었습니다.

## 사내 MCP 5종

모든 서버는 GKE에 배포하고 ArgoCD와 Argo Rollouts의 blue-green 방식으로 운영했습니다. 공통 인증 코드를 공유하되 접근 통제는 각 소스의 특성에 맞췄습니다.

| MCP | 제공 기능 | 접근과 변경 통제 |
| --- | --- | --- |
| BigQuery | SQL 실행, 스키마와 예상 스캔량 조회 | 프로젝트 allowlist, dry-run 참조 검사, SELECT만 허용, 결과 1,000행 제한 |
| Google Sheets/Docs/Slides | 공유 문서 검색, 조회, 편집 | 허용 공유 드라이브와 사용자 권한을 모두 확인. 개인 예외는 승인 근거와 만료일을 두고 읽기만 허용 |
| Discovery | 자산 검색과 리니지 탐색 | 회사 도메인 인증, 서비스 계정으로 고정 카탈로그 조회 |
| Atlassian | Jira와 Confluence 연결 | 공식 MCP 앞단 프록시에서 도구와 사이트를 제한하고 삭제/관리 기능 차단 |
| BookStack | 사내 위키 검색, 조회, 편집 | 조직 그룹 구성원 확인, revision 검사, 큰 삭제 거부, 태그 보호 |

BigQuery MCP는 Domain-Wide Delegation과 Workload Identity를 조합해 키 파일 없이 사용자 신원으로 조회합니다. 실제 BigQuery 감사 로그에 로그인한 사용자가 남는지 확인했습니다. Discovery의 카탈로그 조회는 서비스 계정을 사용하며 이 두 경로를 구분했습니다.

## 인증과 운영 안정화

프록시 뒤에서 OAuth issuer가 HTTP로 노출되는 문제, callback과 Host 설정 문제를 해결하고 RFC 9728 metadata를 구현했습니다. 이후 PKCE S256, redirect URI 검증, 토큰 TTL을 보강했습니다.

멀티 레플리카 전환에서는 MCP 서버 간 Redis 키 공간이 겹치면 다른 서버의 토큰이 통과하는 위험을 찾아 prefix를 분리했습니다. 주기적으로 로그인이 풀리는 문제는 토큰 절대 만료와 저장소 재시작을 따로 분석했습니다. 토큰 저장소를 StatefulSet, PVC, AOF로 바꾸고 파드 삭제 후에도 키와 TTL이 유지되는지 확인했습니다.

11월에는 refresh token을 7일에서 3일로 줄였습니다. 사무실 IP 검사가 로그인 시점에만 이뤄지는 점을 고려한 정책입니다. 새 MCP 프로토콜 요청에 400을 반환하던 SDK도 갱신했습니다. 전환 전후 관측에서 세 서버의 400 응답 합계는 2,186건에서 0건, LB 5xx는 31건에서 0건으로 줄었습니다.

## 감사 로그와 비용 분석

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/diagrams/mcp-audit-dark.png">
  <img src="../../assets/diagrams/mcp-audit.png" alt="MCP 감사 로그의 Kafka, GCS 보관과 BigQuery 실행 정보 분석 경로">
</picture>

[다이어그램 HTML 원본](../../assets/diagrams/mcp-audit.html)

계정, 시각, 접속 IP, 처리 대상, 도구 이름을 기록하고 tool_call과 tool_result를 correlation_id로 연결했습니다. Kafka 파티션 키에도 이메일 대신 correlation_id를 사용했습니다. Cloud Logging과 기간을 맞춰 대조한 일치율은 99.96%였습니다.

사용자와 쿼리 전문, 실행 시간 창으로 감사 로그를 BigQuery JOBS에 연결했습니다. 26,514건 중 25,514건이 매칭돼 매칭률은 96.2%였습니다. 08-27~11-09의 74일 동안 사용자 56명의 실행을 분석했고, 과금 스캔량은 179.5TiB였습니다.

비용 원인을 확인해 보니 와일드카드 샤드 조회, 캐시를 쓰지 못하는 쿼리, 프루닝이 되지 않는 조건이 큰 비중을 차지했습니다. 이를 근거로 MCP 한도 정책과 원천 테이블의 파티션/클러스터링 개선 순서를 정했습니다. 분석 결과를 실제 절감액으로 집계하지는 않았습니다.

## 완료한 결과와 남은 작업

| 구분 | 완료한 범위 | 남은 작업 |
| --- | --- | --- |
| 권한 관리 | 운영 프로젝트 롤 29건 회수, 그룹 기반 데이터셋 ACL 관리, 현황 문서 자동 생성 | 정책 상한을 초과한 부여 12건 처리 대기 |
| MCP | 5종 배포와 운영, 소스별 접근 제한, 인증 보강 | 사용 피드백에 따른 운영 개선 |
| 감사 | 접속기록 수집과 GCS 장기 보관 경로 구축, 로그 대조 | 보관 경로 구축을 이미 1~2년 보관한 실적으로 계산하지 않음 |
| 비용 관리 | 사용량 분석, dry_run 옵션과 한도 초과 표시 구현 | 하드 한도는 자료 기준 미설정, 운영 적용과 절감 효과 검증 필요 |

## 정책을 코드로 검토하기

| 정책·운영 판단 | 공개 코드와 테스트 |
| --- | --- |
| 프로젝트 allowlist, dry-run 참조 검사와 SELECT 제한 | [BigQuery MCP](mcp/bigquery-mcp/README.md) |
| 문서 접근과 만료일·결재 근거를 요구하는 읽기 예외 | [문서 MCP](mcp/google-sheets-mcp/README.md) |
| PKCE, redirect URI와 토큰 TTL 검증 | 두 서버의 `src/auth.py`, `src/config.py`, `test/` |
| 카탈로그는 사용자 신원 확인과 고정 서비스 계정 조회를 분리 | [Discovery MCP](../08-discovery-mcp/mcp-server/README.md) |

서버별 접근 정책은 동일하지 않습니다. BigQuery의 빈 프로젝트 allowlist는 차단이지만, 문서 MCP의 공유 드라이브 허용·차단 목록이 모두 비면 제한이 없는 상태입니다. 운영에서 설정한 정책과 코드 기본값을 구분해 읽어야 합니다. 개인 예외도 승인 범위에 따라 달라지며 테스트는 읽기·쓰기, 소유자 도메인, 만료 조건을 나눠 확인합니다.

공개 소스에 job label 코드가 존재하더라도, 74일 비용 분석은 당시 사용자·쿼리·시간 창 매칭으로 수행했습니다. 후속 코드의 존재를 과거 분석 방법으로 바꾸어 적지 않았습니다. 권한 현황 자동 생성 도구와 Atlassian·BookStack 구현은 이번 첨부 코드에 없어 포함하지 않았습니다.

## 사용 기술

BigQuery, authorized view/dataset, 조직 커스텀 IAM 롤, Terraform, Python, FastMCP, MCP SDK, OAuth, PKCE, Workload Identity, Domain-Wide Delegation, Redis/Valkey, GKE, ArgoCD, Argo Rollouts, Kafka Connect, GCS Parquet

> 내부 프로젝트, 그룹, 사용자와 문서 식별자는 일반화했습니다. 사용량은 명시한 기간의 집계이며 감사 로그 원문은 포함하지 않았습니다.
