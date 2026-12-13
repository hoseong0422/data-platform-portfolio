# 커넥터 설정 검사와 DLQ 진단

운영 코드의 비식별화본이다. 클러스터 없이 설정 계약과 DLQ 파싱을 검토할 수 있다.

| 파일 | 확인할 내용 |
| --- | --- |
| [lint_connectors.py](lint_connectors.py) | 커넥터 단위 규칙과 같은 목적지를 쓰는 커넥터 사이의 파티션 설정 일치 검사 |
| [dlq_inspect.py](dlq_inspect.py) | 원래 topic/partition/offset 추출, 중복 원본 좌표 집계, 값과 오류 미리보기 마스킹 |
| [tests](tests) | 잘못된 설정과 합성 DLQ 레코드에 대한 회귀 검증 |
| [image/Dockerfile](image/Dockerfile) | JDK와 플러그인 런타임 구성 근거. 내부 빌드 파이프라인은 제외 |

```sh
python3 -m unittest discover -s tests -v
```

`kc-release.sh`와 사내 toolbox가 첨부되지 않아, 이에 의존하는 재처리 실행 스크립트와 배포 검증 래퍼는 수록하지 않았다. DLQ 복원 변환 자체는 [DlqReplay SMT](../smt/dlq-replay/src/main/java/com/example/kafka/connect/smt/DlqReplay.java)와 해당 모듈 테스트에서 확인한다. 운영에서 재처리를 완료한 건수는 프로젝트 문서에 적은 관측 기록이며 이 테스트의 결과와 구분한다.
