# Discovery MCP - 데이터 카탈로그와 리니지

## Overview

BigQuery를 Data Lake, Warehouse, Mart로 활용하면서, 데이터가 어디에서 와서 어떤 적재, 변환 단계를 거치는지 확인하기 어려운 문제가 있었습니다. Discovery MCP는 원천 DB, Log, BigQuery 예약 쿼리, BI 소비 지점을 하나의 `asset_id`와 Lineage로 연결하고, Claude의 대화와 Prefab UI에서 탐색할 수 있게 만든 데이터 카탈로그입니다.

비개발자가 Claude에서 데이터의 출처와 사용처를 찾아볼 수 있도록 MCP 도구 16개와 탐색 UI를 제공했습니다.

- 기간: 2026-04 설계, 06 운영 배포, 11 로그 파이프라인 리니지 확장
- 역할: 카탈로그 설계, Airflow 수집 파이프라인과 MCP 서버 개발, 운영을 1인 주도
- 상태: 카탈로그와 MCP 운영 배포 완료, 수집 범위와 데이터 품질 개선 진행 중
- 상태 기준: 2026-12-02 정리 자료

## Problem

데이터를 찾는 일은 테이블 이름을 검색하는 것만으로 끝나지 않았습니다.

- 원천 DB, Log, BigQuery, 적재 설정, 예약 쿼리, BI 리포트가 서로 다른 시스템에 존재
- 날짜 샤드가 논리적으로 같은 자산을 여러 노드로 늘림
- 테이블 Lineage와 컬럼 매핑은 정확도가 다른데 같은 선으로 표현하기 쉬움
- 무제한 그래프와 임의 SQL은 응답 범위와 보안 경계를 예측하기 어려움
- MCP 응답을 Markdown으로만 반환하면 사용자가 자산을 다시 복사하고 다음 질문을 작성해야 함

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/diagrams/discovery-catalog-dark.png">
  <img src="../../assets/diagrams/discovery-catalog.png" alt="Airflow 수집과 BigQuery 카탈로그, Discovery MCP 탐색 구조">
</picture>

[다이어그램 HTML 원본](../../assets/diagrams/discovery-catalog.html)

원천 시스템에 직접 질의하는 별도 UI를 만들지 않고, 수집, 정규화, 조회, 표현 계층을 분리했습니다. 자연어 검색, 표, 그래프는 모두 같은 카탈로그 계약을 바라봅니다.

## Collection & Normalization

Airflow 일배치로 다음 정보를 수집합니다.

- BigQuery 6개 프로젝트의 Information Schema와 Audit Log
- MySQL 17개 DB의 스키마, Airflow와 Embulk 적재 설정
- Looker 등 BI 리소스 metadata
- Kafka, Logstash, Jenkins, Kafka Connect 설정과 BigQuery LOAD job의 원천 경로

수집된 데이터는 현재 상태와 변경 이력을 나누어 `catalog_*` 테이블에 저장합니다.

| 테이블 | 책임 |
| --- | --- |
| `catalog_assets` | 자산의 현재 상태, owner, tag, metadata, last_seen |
| `catalog_columns` | 현재 컬럼 스냅샷 |
| `catalog_columns_history` | 컬럼 추가, 삭제, 타입, nullable 변경 |
| `catalog_lineage` | 테이블 단위 source → destination edge |
| `catalog_lineage_columns` | SQL/Embulk 컬럼 매핑과 confidence |
| `catalog_audit_jobs` | Query, Scheduled Query, DDL 감사 근거 |

### Asset ID

provider family와 원래 경로를 보존하는 `asset_id`를 사용해 BigQuery, MySQL, BI, 파이프라인 자산을 같은 축으로 연결했습니다. 이름 충돌을 막기 위해 source family를 구분하고, 다음 provider를 추가할 수 있도록 asset type과 prefix를 확장 가능하게 두었습니다.

날짜 샤드는 `orders_YYYYMMDD` 같은 물리 테이블을 `orders_*` 논리 자산으로 정규화합니다. 카탈로그의 `shard_group_id`를 우선 사용하고, 메타데이터가 없을 때만 날짜 suffix 규칙으로 보완합니다.

도입 당시 날짜 샤드 569,943개를 논리 자산 702개로 묶었습니다. 이후 로그 파이프라인 수집을 추가해 서비스, 컨테이너, Kafka 토픽, 적재 도구, GCS, BigQuery/ES까지 연결했습니다. 해당 수집 결과는 자산 743개, 관계 911개였습니다.

감사 로그와 리니지의 대상 날짜는 Airflow data interval 기준으로 정합니다. 반면 INFORMATION_SCHEMA의 자산·컬럼은 현재 상태만 조회할 수 있어 실제 수집일을 snapshot 날짜로 유지합니다. 과거 run을 다시 돌렸다고 현재 스키마를 과거 상태처럼 기록하지 않도록 구분했습니다. 같은 대상 날짜의 리니지는 해당 범위를 교체하고 컬럼 리니지는 load job으로 적재했습니다. 권한 문제로 빈 결과가 반환되면 기존 데이터를 지우기 전에 실패하도록 방어 조건도 추가했습니다.

### 행의 단위와 갱신 계약

자산의 현재 상태, 컬럼 변경 사건, 관계의 관측 근거, 일별 사용량은 행의 단위와 보관 기간이 다릅니다. 특히 사용량 총계와 샤드 상세를 같은 테이블에 보관하므로 둘을 그대로 합산하면 중복 집계됩니다.

[데이터 모델과 재처리 계약](MODELING.md)에 논리 키, 파티션·클러스터링, 근거 컬럼, NULL과 추적 실패의 의미를 정리했습니다. 해당 날짜·relation을 지우고 다시 넣는 방식은 재실행을 위한 것이며, 명시적 트랜잭션이 없는 삭제·적재 사이의 실패까지 원자적으로 보호하지는 않습니다.

## Lineage Engine

무제한으로 모든 연결을 반환하지 않고 root 중심 bounded BFS를 적용했습니다.

- upstream, downstream frontier를 분리해 방향을 유지
- 탐색 깊이 1~5, 최근 변경 범위 기본 90일
- 최대 200개 노드, 1,000개 엣지로 응답 크기 제한
- 상한에 도달하면 `truncated=true`와 `depth_reached`를 함께 반환
- root와 관계없는 cross-branch가 섞이지 않도록 같은 방향의 frontier만 확장

테이블 Lineage와 컬럼 Lineage는 별도의 확실성을 가집니다.

- 테이블 관계: Audit Log의 `referenced_tables`와 destination으로 구성
- 컬럼 관계: SQL parser 결과와 Embulk mapping을 별도 저장
- 기본 confidence 0.70 미만의 매핑은 정확한 관계처럼 표시하지 않음
- 컬럼 파싱 실패가 테이블 관계 실패로 전파되지 않도록 분리

### 컬럼 추적률 개선

초기 컬럼 리니지의 출처 추적률은 20.9%였습니다. 이름 매칭만 보강해서는 개선 폭이 작아 SELECT * 추적 실패 500건을 직접 분류했습니다. 그중 55.4%는 프로젝트를 생략한 `dataset.table` 참조를 해석하지 못한 경우였습니다.

쿼리를 실행한 프로젝트로 기본 프로젝트를 보정하고 90일치를 다시 적재해 추적률을 88.0%로 높였습니다. 이는 출처를 연결한 비율이며 모든 컬럼 관계의 정확도가 88%라는 의미는 아닙니다. 뷰는 감사 로그만으로 빠지는 경우가 많아 DDL을 직접 파싱하는 경로를 추가했습니다.

## MCP Tools & Prefab UI

JSON helper tool과 App tool을 같은 MCP registry에 등록했습니다.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/diagrams/discovery-exploration-dark.png">
  <img src="../../assets/diagrams/discovery-exploration.png" alt="소스 선택에서 자산 상세와 리니지 탐색, Claude 대화 컨텍스트 전달까지의 흐름">
</picture>

[다이어그램 HTML 원본](../../assets/diagrams/discovery-exploration.html)

### User-facing surfaces

- Overview: 소스, 컨테이너, 테이블 드릴다운
- Search Assets: Search Index 기반 자산 검색
- Asset Detail: metadata, 컬럼, 변경 이력, 최근 edge
- Lineage Graph: graph, edge 표, 컬럼 매핑
- Recent Changes / Cost / Staleness
- Who Uses / PII Candidates

Prefab UI는 MCP tool의 실행 결과입니다. 별도 프론트엔드와 API를 유지하는 대신 `PrefabApp`, `CallTool`, `SetState`, `SendMessage`로 서버 조회, 화면 상태, 대화 컨텍스트를 연결했습니다.

그래프는 외부 graph runtime에 의존하지 않는 self-contained SVG, CSS, JS로 반환합니다. hover, pin, zoom, 키보드 포커스를 지원하고, node에는 `tabindex`, `role=button`, `aria-pressed`를 적용했습니다.

## Runtime & Trust

### Local stdio

로컬 Claude Desktop은 stdio와 Application Default Credentials(ADC)로 연결했습니다. 개인 개발, 디버깅과 실제 BigQuery smoke test에 적합한 단순한 경로입니다.

### Remote HTTP on GKE

다중 사용자 환경은 FastAPI, FastMCP HTTP runtime으로 분리했습니다.

- OAuth metadata, Dynamic Client Registration, Authorization Code, PKCE(S256)
- access token 기본 1시간, refresh token은 2026-11에 7일에서 3일로 단축
- replica 확장을 위한 Redis TokenStore와 key prefix 분리
- OAuth로 사용자 신원을 확인하고 BigQuery 고정 조회는 Workload Identity 서비스 계정으로 실행

### Fixed reads & audit

사용자 입력으로 임의 SQL을 실행하지 않고 `catalog_*`에 대한 도구별 고정 SELECT만 허용합니다. 모든 도구 호출은 중앙 middleware에서 다음 정보를 기록합니다.

```text
account / user_email
timestamp / time
source / client IP
target / tool arguments
action / tool name
result / success or error
```

## Validation

| 경로 | 검증 범위 |
| --- | --- |
| stdio registry | FastMCP tool registry 로드 |
| HTTP smoke | `/health`, 무토큰 401, initialize, `tools/list`, 인증 middleware |
| BigQuery E2E | 검색, 상세, Lineage, 비용, PII, 적재, 예약 쿼리 조회 |
| MCP Apps | Prefab/JSON 직렬화와 원격 화면 렌더 |
| Security regression | PKCE, redirect URI, token TTL, OAuth client validation |

같은 `asset_id`가 검색 결과, 상세, 관계, 감사 로그까지 이어지는지 확인했습니다. 그래프 상한 도달과 컬럼 파싱 실패도 응답에서 구분해 호출자가 불완전한 결과임을 알 수 있도록 했습니다.

## Results

| 항목 | 확인한 결과 |
| --- | --- |
| 컬럼 리니지 출처 추적률 | 20.9% → 88.0%, 기본 프로젝트 보정 후 90일 재적재 |
| 뷰 리니지 | 뷰 331개 파싱 실패 0, 참조 매칭 97.6% |
| 변경 알림 | 샤드 단위로 묶어 알림 항목 953건 → 107건 |
| 사용 현황 | 08-28~11-09 호출 1,403건, 사용자 31명, 오류율 0.9% |

카탈로그로 실제 운영 문제도 찾아냈습니다.

- 중단된 로그 파이프라인 4개를 발견했습니다. 이 중 Jenkins 인자 오류 1건을 수정하고, 별도 1건은 파이프라인과 잡, 토픽을 정리했습니다.
- 논리 예약쿼리 130개를 사용 여부로 분류해 조회 흔적이 없는 결과를 만드는 38개를 정리 후보로 확인했습니다. 전부 중단하거나 비용을 절감한 상태는 아닙니다.
- BigQuery 자산 641,912건 중 157,335건이 이미 삭제된 테이블을 가리키는 것을 확인했습니다. 특정 DB 관련 데이터를 백업 후 정리했으며 전체 자동 삭제 표시는 남은 과제입니다.
- 수집 태스크가 7일 연속 실패해도 후속 알림 태스크 때문에 DAG가 성공으로 보이던 문제를 찾아 실패 콜백을 추가했습니다.

## 공개 코드로 확인하는 범위

| 영역 | 코드 |
| --- | --- |
| 수집·변환·DDL | [collector 안내](collector/README.md) |
| 기본 프로젝트 보정과 파서 시간 제한 | [컬럼 리니지 파서](collector/parsers/sqlglot_lineage.py) |
| 논리 샤드와 임시 테이블 축약 | [asset_groups.sql](collector/sql/transform/asset_groups.sql), [lineage.sql](collector/sql/transform/lineage.sql) |
| 탐색·owner 검색·리니지 상한 | [MCP 서버와 테스트](mcp-server/README.md) |

코드는 수집·조회 설계를 보여 주며 88.0% 등 운영 지표를 새로 측정한 결과는 아닙니다. 사내 Airflow 공통 모듈, 서비스 매핑과 운영 smoke 환경은 공개 범위에 포함하지 않았습니다.

## 진행 중인 개선

- 삭제된 자산의 자동 표시(tombstone)와 전체 테이블 사용량 추적
- 잘린 리니지 테이블명 보정
- Connected Sheets 소비 관계와 추가 리전 데이터셋 수집
- 미사용 예약쿼리 후보의 담당자 확인과 정리

## Trade-offs

- Discovery MCP는 catalog를 읽는 계층이며 원천 데이터와 카탈로그를 직접 변경하지 않습니다.
- 테이블 Lineage와 컬럼 Lineage를 같은 정확도로 표현하지 않고 confidence와 evidence를 분리했습니다.
- PII 후보 화면은 현재 read-only 조회 범위이며, 상태 변경 UI를 구현 완료로 표현하지 않았습니다.
- 실제 내부 프로젝트명, 자산 ID, 사용자 정보, 자격증명은 일반화했습니다.

## Tech Stack

- **AI / AX**: Claude Team Plan, MCP, MCP Apps, Prefab UI
- **Data / Catalog**: BigQuery, Information Schema, Audit Log, Airflow, Embulk, Looker metadata
- **Runtime / Security**: FastMCP, FastAPI, GKE, OAuth 2.0, PKCE, Redis
- **Lineage / Query**: bounded BFS, SQL parser, `catalog_*`, BigQuery fixed SELECT

> 실제 업무 경험과 운영 검증을 바탕으로 작성했으며, 내부 식별자, 원문 데이터, 접근 자격 증명은 포함하지 않았습니다.
