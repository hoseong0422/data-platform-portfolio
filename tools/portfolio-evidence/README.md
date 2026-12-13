# 포트폴리오 근거와 검증 범위

2026-12-13 제공된 프로젝트 정리 6개와 `evidence/code` 비식별화 소스에서 공개할 구현을 선별했다. Airflow 코드는 별도 조사 스냅샷에서 선별했다. 내부 보고서·메모리 전체, 실제 로그·대화·사용자 명단·운영 자격증명은 복사하지 않았다.

## 근거를 읽는 순서

| 프로젝트 | 공개 구현 | 운영 기록과의 경계 |
| --- | --- | --- |
| [Kafka Connect](../../projects/10-logstash-kafka-connect-migration) | SMT 9개 모듈, lint와 DLQ 진단, Helm 차트 | 운영 당시 테스트 685개, 병행 적재·장애 시험 결과는 당시 관측. 공개 Maven 테스트는 별도 실행 |
| [Discovery](../../projects/08-discovery-mcp) | 수집 파서, DDL·변환 SQL, MCP 서버 | 88.0%는 당시 출처 연결률. 운영 데이터 없이 새 정답률로 측정하지 않음 |
| [데이터 접근](../../projects/06-ax) | BigQuery·문서 MCP, 정책·OAuth·감사 로그 | 29건 권한 회수와 비용 매칭률은 운영 기록. 실제 IAM·Drive 접근을 로컬 테스트로 재현하지 않음 |
| [관측](../../projects/11-observability-platform) | JMX 차트, 재작성한 진단 SQL 예시 | 전체 OTel 환경과 당시 로그 원본은 미포함. SQL 예시를 운영 코드 원문으로 표현하지 않음 |
| [Airflow](../../projects/12-airflow3-migration) | Factory와 호환 import 스냅샷 | 서로 다른 스냅샷이며 단독 배포 불가. 처리량·node-hours는 날짜별 운영 관측 |
| [개발 맥락](../../projects/13-development-context) | 서버·hook·마이그레이션·MCP·UI·테스트·차트 | 검색 평가 질의·운영 DB 미포함. 이용자 2명과 일괄 호출 제외 지표를 유지 |

## 공개본에서 조정한 부분

- 업무 로그 2개가 제외된 SMT 체인 테스트를 최소 스키마의 합성 입력으로 대체했다.
- 비식별화로 깨진 Java 식별자와 로그 패키지 정규식을 실제 `com.example` 패키지에 맞췄다.
- ContextHub의 작업 키는 형식이 유효한 `PROJ-1234`로, 서로 다른 키는 `PROJ-5678`로 분리했다. BigQuery dataset의 하이픈도 밑줄로 바꿨다.
- 문서 접근 정책 테스트의 내부·외부 소유자 도메인이 같은 값으로 치환돼 있어 `example.com`과 `external.example`로 분리했다.
- OAuth 테스트에는 가짜 서버 callback을 명시했다. 설정이 없으면 실패하는 제품 동작은 유지했다.
- `kc-release.sh`가 없는 DLQ 실행 래퍼와 해당 실행 테스트는 제외했다. 원본 좌표 복원 SMT와 진단·마스킹 테스트는 포함했다.
- 미첨부 `usage_report.py`만 검증하는 테스트는 제외했다. 검색 평가 실행기는 남겼지만 내부 평가 질의와 운영 DB는 제외했다.
- Connect 차트의 이전 기본 이미지 태그를 7.9.2로 맞추고 예시 브로커·그룹·내부 토픽을 명시했다. 사내 플러그인은 기본 공개 이미지에 포함돼 있지 않다.
- 운영 배포 가이드 대신 코드 위치와 로컬 검증 범위를 설명하는 README를 작성했다. 첨부된 의존성 버전은 보존했다.
- ContextHub에 빠진 `uv.lock`은 공개본의 선언된 의존성을 다시 해석해 생성하고 frozen 설치 환경에서도 169개 테스트를 통과했다. 과거 운영 이미지의 lock을 복구한 것으로 표현하지 않는다.

마스킹 테스트의 AWS 문서 예시 키와 반복 문자로 만든 토큰은 테스트 입력이다. 실제 비밀값으로 교체하지 않는다.

## 재현 방법

프로젝트별 의존성을 각 가상환경에 설치해 실행한다. MCP 서버는 모듈 이름이 겹치므로 한 pytest 프로세스에서 합쳐 실행하지 않는다.

```sh
# 레포 루트: 구문과 Markdown 로컬 링크 검사, 앱 import·클러스터 접근 없음
python3 tools/portfolio-evidence/verify.py

# JDK 17 이상
cd projects/10-logstash-kafka-connect-migration/smt
mvn test
```

| 범위 | 해당 디렉터리의 검증 명령 |
| --- | --- |
| [설정·DLQ 진단](../../projects/10-logstash-kafka-connect-migration/tools) | `python3 -m unittest discover -s tests -v` |
| [BigQuery MCP](../../projects/06-ax/mcp/bigquery-mcp) | `python -m pytest -q` |
| [문서 MCP](../../projects/06-ax/mcp/google-sheets-mcp) | `python -m pytest -q` |
| [Discovery MCP](../../projects/08-discovery-mcp/mcp-server) | `python -m pytest -q` |
| [ContextHub](../../projects/13-development-context/server) | `uv sync --group dev` 이후 `uv run pytest -q` |

Vector 차트는 `helm repo add vector https://helm.vector.dev`와 `helm dependency build .`로 의존성을 받아야 한다. 내려받은 tgz는 공개 코드 변경에 포함하지 않는다. [Connect 선택 기능 예시](../../projects/10-logstash-kafka-connect-migration/helm/kafka-connect/examples/values.yaml)를 사용하면 기본값에서는 꺼진 등록 Job·사전 생성·JMX·PDB도 렌더링할 수 있다.

## 2026-12-13 검증 기록

| 범위 | 결과 |
| --- | --- |
| Java SMT | 696 tests, failures 0, errors 0, skipped 0 |
| 설정 lint·DLQ 진단 | 28 tests 통과 |
| BigQuery MCP | 43 tests 통과 |
| 문서 MCP | 71 tests 통과 |
| Discovery MCP | 27 tests 통과 |
| ContextHub | 169 tests 통과 |

Python은 3.12.11, Maven 검증 JDK는 22.0.1(프로젝트 컴파일 target 17)이다. Python 테스트 의존성은 임시 가상환경에 설치했고, 검증에 사용한 pytest는 9.2.0이다. 외부 API는 가짜 응답으로 대체했으며 배포·운영 데이터 조회를 수행하지 않았다. Helm 렌더와 구문 검사 범위는 [검증 결과](validation.json)에 기록했다.
