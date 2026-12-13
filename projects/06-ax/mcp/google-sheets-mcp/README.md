# 문서 MCP 접근 정책 코드

운영 코드의 비식별화본이다. 사용자·프로젝트·도메인과 배포 값은 예시로 치환했다.


| 주장 | 근거 |
| --- | --- |
| 허용 공유 드라이브와 사용자의 접근 권한을 함께 검사 | [drive_policy.py](src/drive_policy.py), [access_policy.py](src/access_policy.py) |
| 개인 예외의 만료일·결재 근거 필수, 읽기 전용 | [정책 파싱과 authorize_file](src/access_policy.py), [FakeDrive 정책 테스트](test/test_access_policy.py) |
| Docs·Slides에도 같은 정책 적용 | [docs_slides_client.py](src/docs_slides_client.py), [테스트](test/test_docs_slides.py) |
| 서버별 토큰 저장소 구분 | [설정](src/config.py), [인증](src/auth.py) |

## 로컬 검증

Python 3.12 이상에서 `requirements.txt`의 의존성과 pytest를 설치한 뒤, 이 디렉터리에서 실행한다.

```sh
python -m pytest -q
```

pytest의 `pythonpath = ["src"]` 설정을 포함한다. 테스트는 외부 API를 대체하며 실제 Google·Redis·GKE 연동의 성공을 증명하지 않는다. 서버 실행에는 별도 OAuth 설정, 정책, 자격증명과 배포 환경이 필요하다. 사내 배포 매니페스트와 운영 smoke 스크립트는 포함하지 않았다.
