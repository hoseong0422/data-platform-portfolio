# ContextHub 서버 코드

PR 수집, 결정적 자산·작업 키 추출, 근거 기반 맥락 생성, SQLite 저장과 검색, 웹 UI와 MCP를 구현한 비식별화본이다.

| 설계 판단 | 코드와 검증 |
| --- | --- |
| 명시된 작업 키만 연결 | [extract.py](src/contexthub/extract.py), [test_extract.py](tests/test_extract.py) |
| 에이전트 도구를 처리 중인 PR 범위로 제한 | [agent.py](src/contexthub/agent.py), [test_agent.py](tests/test_agent.py) |
| revision·현재 공개본 분리 | [store.py](src/contexthub/store.py), [migrations](migrations) |
| 한국어 단어 검색과 BM25 | [store.py](src/contexthub/store.py), [test_store.py](tests/test_store.py) |
| 발췌 소유자와 접근 경계 | [auth.py](src/contexthub/auth.py), [test_app_guard.py](tests/test_app_guard.py) |
| 서버·hook 마스킹 규칙 일치 | [test_redaction.py](tests/test_redaction.py) |
| 채택된 Slack 논의만 조회 | [slack_collect.py](src/contexthub/slack_collect.py), [test_slack_mcp.py](tests/test_slack_mcp.py) |
| 조회 기록과 발췌 보관 기한 | [usage.py](src/contexthub/usage.py), [test_usage.py](tests/test_usage.py), [test_excerpt.py](tests/test_excerpt.py) |

## 검증

Python 3.12 이상에서 다음 명령을 이 디렉터리에서 실행한다.

```sh
uv sync --group dev
uv run pytest -q
```

첨부본에는 lock 파일이 없어 공개본에서 의존성을 다시 해석해 `uv.lock`을 생성하고 `--frozen` 환경에서도 테스트했다. 이 lock은 과거 운영 이미지의 의존성을 복원한 기록이 아니다. Dockerfile은 이 파일을 사용하지만 이미지 빌드·배포는 검증하지 않았다.

실제 API 호출 대신 가짜 GitHub·Slack·LLM과 임시 SQLite로 검증한다. 서버를 운영하려면 별도 계정·정책·토큰·PVC가 필요하다. 기본 도메인·ID 토큰 audience·모델 이름은 첨부 스냅샷의 예시이며 유효한 배포 설정을 의미하지 않는다.

공개 테스트의 작업 키는 `PROJ-1234`처럼 파서가 인식할 수 있는 합성 값으로 수정했다. BigQuery dataset 예시도 하이픈 대신 밑줄로 바꿨다. 서로 다른 작업 키를 같은 placeholder로 치환해 생긴 충돌을 분리했다. 제품 로직을 바꾸거나 정답을 완화해 테스트를 통과시키지는 않았다.

내부 평가 질의와 `usage_report.py`는 첨부되지 않았다. 해당 리포트 전용 테스트는 제외했다. [검색 평가 실행기](eval/run_search_eval.py)는 남겼지만 공개 평가 세트가 없으므로 문서의 Recall@5·MRR을 여기서 재현했다고 주장하지 않는다. 백업 구현도 포함하지 않는다.
