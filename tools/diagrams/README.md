# 포트폴리오 다이어그램

[stack-diagram](https://github.com/caru-ini/stack-diagram) 스킬의 템플릿과 빌더로 만든 아키텍처 다이어그램입니다. README에는 라이트/다크 PNG를 표시하며, 각 이미지 아래에서 네트워크 없이 열리는 HTML 원본으로 이동할 수 있습니다.

## 파일 구성

- `specs.json`: 노드, 관계, 그룹과 배치 정의
- `icons.json`: 공식 로고와 일반 개념용 Lucide 아이콘 목록
- `build.py`: 스킬 템플릿을 채우고 공식 HTML 빌더와 PNG 렌더러를 실행하는 스크립트
- `../../assets/diagrams/`: HTML 원본과 라이트/다크 PNG

기존 아키텍처 PNG와 텍스트 구조도는 이 다이어그램으로 교체했습니다. 코드 예제, 디렉터리 트리, 지표 정의와 기능 화면 캡처는 해당 문서에 유지했습니다.

## 다시 생성하기

Python 3.9 이상과 설치된 `stack-diagram` 스킬이 필요합니다. `--skill-root`로 설치 위치를 바꿀 수 있습니다. 아래 명령은 저장소 루트에서 실행합니다.

```bash
uv venv /tmp/portfolio-diagram-env --python python3
uv pip install --python /tmp/portfolio-diagram-env/bin/python playwright
/tmp/portfolio-diagram-env/bin/python -m playwright install chromium
/tmp/portfolio-diagram-env/bin/python tools/diagrams/build.py \
  --icons /tmp/portfolio-stack-icons --fetch --render
```

`--only discovery-catalog`처럼 지정하면 한 장만 다시 생성할 수 있습니다. PNG는 HTML을 Chromium에서 렌더해 만들며, HTML과 별도로 그리지 않습니다. 생성 후 두 테마에서 글자와 화살표 겹침, 잘림을 확인합니다.

## 다이어그램 목록

| 다이어그램 | HTML | 라이트 | 다크 |
| --- | --- | --- | --- |
| VM log pipeline | [HTML](../../assets/diagrams/vm-log-pipeline.html) | [PNG](../../assets/diagrams/vm-log-pipeline.png) | [PNG](../../assets/diagrams/vm-log-pipeline-dark.png) |
| Vector collection before direct file access | [HTML](../../assets/diagrams/vector-before.html) | [PNG](../../assets/diagrams/vector-before.png) | [PNG](../../assets/diagrams/vector-before-dark.png) |
| Vector agent and deployment ownership | [HTML](../../assets/diagrams/vector-after.html) | [PNG](../../assets/diagrams/vector-after.png) | [PNG](../../assets/diagrams/vector-after-dark.png) |
| BigQuery ingestion and transformation | [HTML](../../assets/diagrams/bigquery-management.html) | [PNG](../../assets/diagrams/bigquery-management.png) | [PNG](../../assets/diagrams/bigquery-management-dark.png) |
| Streaming anomaly detection PoC | [HTML](../../assets/diagrams/stream-alert-poc.html) | [PNG](../../assets/diagrams/stream-alert-poc.png) | [PNG](../../assets/diagrams/stream-alert-poc-dark.png) |
| Redash export policy enforcement | [HTML](../../assets/diagrams/redash-export-control.html) | [PNG](../../assets/diagrams/redash-export-control.png) | [PNG](../../assets/diagrams/redash-export-control-dark.png) |
| Declarative Airflow and Embulk jobs | [HTML](../../assets/diagrams/embulk-batch.html) | [PNG](../../assets/diagrams/embulk-batch.png) | [PNG](../../assets/diagrams/embulk-batch-dark.png) |
| Controlled data access through internal MCP servers | [HTML](../../assets/diagrams/data-access-platform.html) | [PNG](../../assets/diagrams/data-access-platform.png) | [PNG](../../assets/diagrams/data-access-platform-dark.png) |
| MCP audit collection and usage analysis | [HTML](../../assets/diagrams/mcp-audit.html) | [PNG](../../assets/diagrams/mcp-audit.png) | [PNG](../../assets/diagrams/mcp-audit-dark.png) |
| LLM access and cost ownership | [HTML](../../assets/diagrams/llm-gateway.html) | [PNG](../../assets/diagrams/llm-gateway.png) | [PNG](../../assets/diagrams/llm-gateway-dark.png) |
| LiteLLM database migration and pooling | [HTML](../../assets/diagrams/litellm-database.html) | [PNG](../../assets/diagrams/litellm-database.png) | [PNG](../../assets/diagrams/litellm-database-dark.png) |
| LiteLLM staged database cutover | [HTML](../../assets/diagrams/litellm-cutover.html) | [PNG](../../assets/diagrams/litellm-cutover.png) | [PNG](../../assets/diagrams/litellm-cutover-dark.png) |
| Discovery catalog collection and exploration | [HTML](../../assets/diagrams/discovery-catalog.html) | [PNG](../../assets/diagrams/discovery-catalog.png) | [PNG](../../assets/diagrams/discovery-catalog-dark.png) |
| Discovery MCP Apps interaction | [HTML](../../assets/diagrams/discovery-exploration.html) | [PNG](../../assets/diagrams/discovery-exploration.png) | [PNG](../../assets/diagrams/discovery-exploration-dark.png) |
| Claude telemetry lifecycle | [HTML](../../assets/diagrams/claude-lifecycle.html) | [PNG](../../assets/diagrams/claude-lifecycle.png) | [PNG](../../assets/diagrams/claude-lifecycle-dark.png) |
| Kafka Connect migration with recoverable failures | [HTML](../../assets/diagrams/connect-migration.html) | [PNG](../../assets/diagrams/connect-migration.png) | [PNG](../../assets/diagrams/connect-migration-dark.png) |
| Data-platform observability | [HTML](../../assets/diagrams/observability-platform.html) | [PNG](../../assets/diagrams/observability-platform.png) | [PNG](../../assets/diagrams/observability-platform-dark.png) |
| Airflow 3 task isolation and capacity controls | [HTML](../../assets/diagrams/airflow3-runtime.html) | [PNG](../../assets/diagrams/airflow3-runtime.png) | [PNG](../../assets/diagrams/airflow3-runtime-dark.png) |
| Elasticsearch index lifecycle policy | [HTML](../../assets/diagrams/elasticsearch-ilm.html) | [PNG](../../assets/diagrams/elasticsearch-ilm.png) | [PNG](../../assets/diagrams/elasticsearch-ilm-dark.png) |
| PR development context collection and retrieval | [HTML](../../assets/diagrams/development-context.html) | [PNG](../../assets/diagrams/development-context.png) | [PNG](../../assets/diagrams/development-context-dark.png) |

## 라이선스와 출처

HTML에 사용한 로고 출처를 표시했습니다. Google Cloud와 Kubernetes의 제품/리소스 아이콘은 공식 패키지에서, CNCF 프로젝트는 CNCF Artwork에서 가져옵니다. 나머지 기술 로고는 스킬의 svgl, devicon, gilbarbara/logos 경로를 사용합니다. 일반 개념은 Lucide 아이콘으로 표현했습니다. 개별 로고 파일이나 공급사의 아이콘 패키지는 저장소에 포함하지 않습니다.

스킬 템플릿의 MIT 라이선스와 HTML에 포함된 Geist, JetBrains Mono 폰트의 SIL Open Font License는 [licenses](licenses)에 보관했습니다. 로고의 상표권은 각 소유자에게 있습니다.
