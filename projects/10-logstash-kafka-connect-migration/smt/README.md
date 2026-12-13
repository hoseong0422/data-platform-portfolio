# Logstash 호환 SMT와 Predicate

운영에 사용한 Java 코드와 테스트를 비식별화했다. Kafka Connect 3.9.1 API와 JDK 17을 기준으로 한다.

| 모듈 | 검토할 동작 |
| --- | --- |
| [logstash-timestamp](logstash-timestamp) | UTC timestamp 정밀도, 파싱 실패 태그와 원본 보존 |
| [timestamp-not-today](timestamp-not-today) | 시스템 시계가 아닌 레코드 시각 기준 필터, 지연 허용 창 |
| [field-default](field-default) | 중첩 필드 기본값과 boolean·정수 변환 |
| [field-condition](field-condition) | 조건식과 타입 검사 |
| [drop-rule](drop-rule) | 필드·레코드 제거와 집계 로그 |
| [dlq-replay](dlq-replay) | DLQ 원본 좌표 복원과 같은 문서 ID로 재처리 |
| [date-sharded-topic](date-sharded-topic) | 레코드 날짜별 목적지 라우팅 |
| [fixed-schema-json](fixed-schema-json) | schemaless JSON을 명시한 스키마로 변환 |
| [key-value-array](key-value-array) | Map을 key/value 배열로 변환 |

```sh
# JDK 17 이상에서 이 디렉터리 기준
mvn test
```

운영 검증 기록의 ‘SMT 테스트 685개’는 당시 범위의 수치다. 첨부본에는 후속 모듈과 테스트가 포함돼 있으며 공개본의 실행 수와 구분한다. 원본 업무 로그 2개는 제외하고, 해당 로그를 읽던 `SmtChainTest`를 최소 스키마의 합성 입력으로 대체했다. 합성 테스트는 운영 로그 전건 대조를 재현하지 않는다.

다른 JSONL은 Logstash 조건·형식 대조용 픽스처다. Maven 테스트가 이를 읽어 회귀를 확인하지만, 실행 중 Logstash 컨테이너를 새로 띄워 원본 출력을 다시 생성하는 방식은 아니다. 모듈별 기대값과 입력/출력 쌍을 함께 검토할 수 있다.
