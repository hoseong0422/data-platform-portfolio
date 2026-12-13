# 저장소 장애 진단 예시

[diagnose_storage.sql](diagnose_storage.sql)은 작은 파트, TTL 실패, 메모리 오류를 구분하던 조사 관점을 읽기 전용 SQL로 재작성한 예시다. 당시 운영 쿼리나 원시 조회 결과를 공개한 것이 아니다. 시스템 테이블과 로그 활성화 여부는 환경에 따라 다르다.

Connect JMX 수집 설정은 [실제 차트의 exporter 설정](../../10-logstash-kafka-connect-migration/helm/kafka-connect/templates/configmap-jmx-exporter.yaml)과 [워커 MBean 매핑](../../10-logstash-kafka-connect-migration/helm/kafka-connect/values.yaml)에 있다. 그 코드도 전체 OTel 파이프라인을 재현하지는 않는다.

메모리 사용량 하나로 원인을 단정하지 않고, 오류가 발생한 테이블·머지 형식·파트 크기·TTL 실패 경로를 함께 확인한 접근을 보여준다. 운영 중 머지 중단이나 파티션 삭제 같은 변경 명령은 예시에 포함하지 않았다.
