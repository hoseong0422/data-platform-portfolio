# 개인 동의 기반 수집 클라이언트

운영 클라이언트의 비식별화본이다. 서버 URL·허용 저장소·계정 매핑은 예시이며 자동 설치나 전송은 수행하지 않는다.

| 코드 | 확인할 내용 |
| --- | --- |
| [hooks/post_tool_use.py](hooks/post_tool_use.py) | PR 생성 감지와 발췌 전송 진입점 |
| [hooks/_excerpt.py](hooks/_excerpt.py) | 사용자·assistant 텍스트 허용 목록 추출과 기계 브리프 제거 |
| [hooks/_redaction.py](hooks/_redaction.py) | 서버와 동일한 마스킹 규칙 |
| [hooks/mcp_proxy.py](hooks/mcp_proxy.py) | 로컬 stdio와 원격 MCP 사이 ID 토큰 전달 |
| [backfill_sessions.py](backfill_sessions.py) | 과거 본인 PR의 발췌 미리보기와 전송 흐름 |

개인 hook 설치가 수집 동의의 경계다. 공개 예시의 검증은 [서버 테스트](../server/tests)에서 임시 파일·가짜 네트워크를 이용해 수행한다. 사내 배포 안내와 기기별 설정은 제외했다.
