-- 장애 조사에서 사용한 관점을 공개용 읽기 전용 쿼리로 재작성했다.
-- 운영에서 실행한 SQL 원문이나 당시 측정 결과가 아니다.
-- system.* 로그 테이블이 활성화된 환경을 전제로 한다.

-- 1. 작은 파트와 Compact/Wide 분포를 분리한다.
SELECT database, table, part_type,
       count() AS active_parts,
       sum(rows) AS total_rows,
       sum(bytes_on_disk) AS bytes_on_disk
FROM system.parts
WHERE active
GROUP BY database, table, part_type
ORDER BY bytes_on_disk DESC;

-- 2. TTL drop 실패를 일반 머지와 분리한다.
SELECT database, table, event_type, error, exception,
       count() AS events
FROM system.part_log
WHERE event_time >= now() - INTERVAL 1 DAY AND error != 0
GROUP BY database, table, event_type, error, exception
ORDER BY events DESC
LIMIT 50;

-- 3. system 테이블의 머지는 part_log만으로 놓칠 수 있어 서버 로그도 확인한다.
SELECT logger_name, count() AS errors
FROM system.text_log
WHERE event_time >= now() - INTERVAL 1 HOUR
  AND (position(message, 'Code: 241') > 0
       OR position(message, 'MEMORY_LIMIT_EXCEEDED') > 0)
GROUP BY logger_name
ORDER BY errors DESC;
