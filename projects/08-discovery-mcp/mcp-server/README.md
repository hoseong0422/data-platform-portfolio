# Discovery MCP 조회 코드

운영 코드의 비식별화본이다. 사용자·프로젝트·도메인과 배포 값은 예시로 치환했다.


| 주장 | 근거 |
| --- | --- |
| 노드·엣지 상한과 샤드 정규화 | [lineage.py](src/discovery/lineage.py) |
| 카탈로그 검색과 owner 검색 | [search.py](src/discovery/search.py), [owner 테스트](test/test_owner_search.py) |
| 예약쿼리 소비 상태 판정 | [scheduled.py](src/discovery/scheduled.py) |
| 도구 등록과 감사 로깅 | [server.py](src/server.py) |
| 외부 CDN 없는 리니지 표현 | [lineage_html.py](src/discovery/lineage_html.py) |

## 로컬 검증

Python 3.12 이상에서 `requirements.txt`의 의존성과 pytest를 설치한 뒤, 이 디렉터리에서 실행한다.

```sh
python -m pytest -q
```

pytest의 `pythonpath = ["src"]` 설정을 포함한다. 테스트는 외부 API를 대체하며 실제 Google·Redis·GKE 연동의 성공을 증명하지 않는다. 서버 실행에는 별도 OAuth 설정, 정책, 자격증명과 배포 환경이 필요하다. 사내 배포 매니페스트와 운영 smoke 스크립트는 포함하지 않았다.
