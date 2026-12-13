# BigQuery MCP 코드

운영 코드의 비식별화본이다. 사용자·프로젝트·도메인과 배포 값은 예시로 치환했다.


| 주장 | 근거 |
| --- | --- |
| 허용 프로젝트가 비어 있으면 차단 | [access_policy.py](src/access_policy.py) |
| dry-run 참조 테이블 검사, SELECT 제한, 예상 스캔·비용 | [bigquery_client.py](src/bigquery_client.py), [dry-run 테스트](test/test_execute_sql_dry_run.py) |
| PKCE·redirect URI·토큰 TTL | [auth.py](src/auth.py), [설정](src/config.py), [테스트](test) |
| correlation ID 기반 감사 이벤트 | [audit_publisher.py](src/audit_publisher.py) |

한도 설정 코드가 존재하는 것과 운영에서 하드 한도를 적용한 것은 구분한다. 첨부 운영 기록의 한도는 미설정이며 실제 비용 절감 성과로 집계하지 않는다.

## 로컬 검증

Python 3.12 이상에서 `requirements.txt`의 의존성과 pytest를 설치한 뒤, 이 디렉터리에서 실행한다.

```sh
python -m pytest -q
```

pytest의 `pythonpath = ["src"]` 설정을 포함한다. 테스트는 외부 API를 대체하며 실제 Google·Redis·GKE 연동의 성공을 증명하지 않는다. 서버 실행에는 별도 OAuth 설정, 정책, 자격증명과 배포 환경이 필요하다. 사내 배포 매니페스트와 운영 smoke 스크립트는 포함하지 않았다.
