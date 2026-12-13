package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Range;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.data.Field;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.transforms.predicates.Predicate;

import java.time.DateTimeException;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeFormatterBuilder;
import java.time.temporal.ChronoField;
import java.util.Date;
import java.util.Map;

/**
 * 이벤트 시각({@code @timestamp})의 날짜가 <b>Kafka 레코드 타임스탬프의 날짜</b>와 다르면 {@code true}.
 * 표준 {@link org.apache.kafka.connect.transforms.Filter} 와 함께 써서 Logstash 의
 * "KST 기준 오늘이 아니면 버림" 을 대체한다.
 *
 * <pre>
 * transforms=notToday,...
 * transforms.notToday.type=org.apache.kafka.connect.transforms.Filter
 * transforms.notToday.predicate=notTodayKst
 * predicates=notTodayKst
 * predicates.notTodayKst.type=com.example.kafka.connect.smt.TimestampNotToday
 * </pre>
 *
 * <h2>Logstash 와 다른 점 — "오늘" 의 기준</h2>
 * Logstash(ruby filter, 2026-11-11 설정 스냅샷 39개 파이프라인)는 {@code Time.now} 의 KST 날짜와 비교한다.
 * 장애 뒤 자정을 넘겨 재처리하면 전날분이 전부 버려지고, 처리할 때마다 결과가 달라진다.
 * 이 Predicate 는 <b>레코드 타임스탬프</b>({@code record.timestamp()}, 보통 CreateTime)의 날짜와 비교한다.
 * 실시간 처리에서는 레코드 시각 ≈ 현재 시각이라 결과가 사실상 같고, 재처리해도 같은 판정이다.
 * <b>현재 시각(시스템 시계)을 읽는 코드가 없다</b> — 테스트가 바이트코드로 확인한다.
 *
 * <h2>판정</h2>
 * <ul>
 *   <li>이벤트 날짜 ≠ 레코드 날짜 → {@code true}(버림). 미래(이벤트 날짜 &gt; 레코드 날짜)도 버린다 — Logstash 의 {@code !=} 와 같다.</li>
 *   <li>필드 없음 / {@code null} / 못 읽는 값(숫자 epoch, 빈 문자열 포함) → {@code false}(통과).
 *       Logstash 는 이때 {@code @timestamp} 에 수신 시각을 넣으므로 항상 "오늘" 이라 통과한다.
 *       ({@code unless ts → cancel} 분기는 실행되지 않는 코드다.)</li>
 *   <li>레코드 타임스탬프 없음({@code null}·음수) → {@code false}(통과). 비교 기준이 없을 때 데이터를 잃지 않는 쪽을 택한다.</li>
 *   <li>tombstone({@code null} 값), Map·Struct 가 아닌 값 → {@code false}(통과).</li>
 *   <li>{@code Struct} → 읽기만 하므로 지원한다. 스키마에 필드가 없으면 통과. 문자열과 {@code Timestamp}(Date) 필드를 읽는다.</li>
 * </ul>
 * 예외를 던지지 않는다 — Predicate 가 예외를 던지면 태스크가 죽거나 DLQ 로 가는데, 판정할 수 없는 레코드는
 * Logstash 에서도 통과했다.
 *
 * <h2>과거 허용 폭 — {@code max.past.days}</h2>
 * 기본 {@code 0} 은 위 판정 그대로다({@code timezone} 날짜가 다르면 버림). {@code 1} 이상이면 비교 기준이 바뀐다:
 * <ul>
 *   <li>날짜는 {@code window.timezone}(기본 UTC)으로 센다. {@code timezone} 은 쓰지 않는다.</li>
 *   <li>이벤트 날짜 &gt; 레코드 날짜(미래) → {@code true}(버림). 미래 index 를 미리 만들면 그 index 의 ILM 타이머가 일찍 시작된다.</li>
 *   <li>레코드 날짜 − 이벤트 날짜 &gt; N → {@code true}(버림). N 일 이내 과거 → {@code false}(통과).</li>
 * </ul>
 * ES index 날짜는 {@code DateShardedTopic} 이 {@code @timestamp} 의 {@code timezone}(UTC) 날짜로 정하고, ILM 쓰기 차단
 * (forcemerge 뒤 {@code index.blocks.write=true})도 index 생성 시각(UTC 자정 직후) 기준이다. 차단된 index 로 레코드가 가면
 * 싱크 태스크가 FAILED 로 멈추므로(DLQ 로 가지 않는다) 허용 폭은 index 날짜와 같은 시간대로 세야 한다 —
 * {@code window.timezone} 은 {@code DateShardedTopic} 의 {@code timezone} 과 같게 둔다.
 * 필드 없음·파싱 실패·레코드 시각 없음·tombstone·Struct 처리는 N 과 무관하게 같다.
 *
 * <h2>파서</h2>
 * {@code LogstashTimestamp} 와 같은 구성(Logstash 8.x {@code LENIENT_ISO_DATE_TIME_FORMATTER})이다 —
 * {@code …Z} 나노초, {@code +09:00}, {@code +0900}, 날짜만 등. 오프셋 없는 값은 {@code default.timezone}(기본 UTC)으로 읽는다.
 * 같은 체인에 {@code LogstashTimestamp} 가 있으면 둘의 {@code default.timezone} 을 같게 둔다 — 그래야 순서와 무관하게 같은 판정이다.
 * 소수부는 날짜를 바꾸지 않으므로(Logstash 7.x 의 밀리초 버림은 자정을 넘지 않는다) 두 Logstash 버전과 판정이 같다.
 */
public class TimestampNotToday<R extends ConnectRecord<R>> implements Predicate<R> {

  public static final String FIELD_CONFIG = "field";
  public static final String TIMEZONE_CONFIG = "timezone";
  public static final String DEFAULT_TIMEZONE_CONFIG = "default.timezone";
  public static final String MAX_PAST_DAYS_CONFIG = "max.past.days";
  public static final String WINDOW_TIMEZONE_CONFIG = "window.timezone";

  private static final ConfigDef CONFIG_DEF = new ConfigDef()
      .define(
          FIELD_CONFIG,
          Type.STRING,
          "@timestamp",
          Importance.HIGH,
          "이벤트 시각 값 필드. 없거나 못 읽으면 통과(false).")
      .define(
          TIMEZONE_CONFIG,
          Type.STRING,
          "Asia/Seoul",
          Importance.HIGH,
          "max.past.days=0 일 때 날짜를 비교할 시간대. Logstash ruby 의 (t.utc + 9*3600).strftime(\"%Y%m%d\") 와 같게 "
              + "기본 Asia/Seoul. max.past.days 가 1 이상이면 쓰지 않는다(window.timezone 을 쓴다).")
      .define(
          DEFAULT_TIMEZONE_CONFIG,
          Type.STRING,
          "UTC",
          Importance.LOW,
          "오프셋이 없는 문자열(예: 2026-11-10T08:00:00)을 해석할 시간대. LogstashTimestamp 의 같은 설정과 맞춘다.")
      .define(
          MAX_PAST_DAYS_CONFIG,
          Type.INT,
          0,
          Range.atLeast(0),
          Importance.MEDIUM,
          "과거 허용 폭(일). 0 이면 timezone 날짜가 레코드 날짜와 다르면 버린다(기존 동작). "
              + "1 이상이면 window.timezone 날짜로 세어, 이벤트가 레코드보다 미래 날짜이거나 N 일보다 오래되면 버린다.")
      .define(
          WINDOW_TIMEZONE_CONFIG,
          Type.STRING,
          "UTC",
          Importance.MEDIUM,
          "max.past.days 가 1 이상일 때 날짜를 세는 시간대. ES index 날짜를 정하는 DateShardedTopic 의 timezone 과 같게 둔다"
              + "(ILM 쓰기 차단이 index 날짜 기준이기 때문). max.past.days=0 이면 쓰지 않는다.");

  private String field;
  private ZoneId zone;
  private int maxPastDays;
  private DateTimeFormatter parser;

  @Override
  public void configure(Map<String, ?> configs) {
    var values = CONFIG_DEF.parse(configs);
    field = ((String) values.get(FIELD_CONFIG)).trim();
    if (field.isEmpty()) {
      throw new ConfigException(FIELD_CONFIG, field, "필드 이름이 비어 있다.");
    }
    maxPastDays = (Integer) values.get(MAX_PAST_DAYS_CONFIG);
    // N=0 이면 timezone, N≥1 이면 window.timezone 으로 센다. 둘 다 설정 시점에 검증한다.
    ZoneId sameDayZone = zoneOf(TIMEZONE_CONFIG, (String) values.get(TIMEZONE_CONFIG));
    ZoneId windowZone = zoneOf(WINDOW_TIMEZONE_CONFIG, (String) values.get(WINDOW_TIMEZONE_CONFIG));
    zone = maxPastDays == 0 ? sameDayZone : windowZone;
    parser = lenientIso(zoneOf(DEFAULT_TIMEZONE_CONFIG, (String) values.get(DEFAULT_TIMEZONE_CONFIG)));
  }

  private static ZoneId zoneOf(String key, String raw) {
    String tz = raw.trim();
    try {
      return ZoneId.of(tz);
    } catch (DateTimeException e) {
      throw new ConfigException(key, tz, "알 수 없는 시간대다.");
    }
  }

  /** {@code LogstashTimestamp.lenientIso} 와 같은 구성. 모듈 간 의존을 만들지 않으려고 복사했다. */
  private static DateTimeFormatter lenientIso(ZoneId zone) {
    return new DateTimeFormatterBuilder()
        .parseCaseInsensitive()
        .append(DateTimeFormatter.ISO_LOCAL_DATE)
        .optionalStart().appendLiteral('T').append(DateTimeFormatter.ISO_LOCAL_TIME).optionalEnd()
        .optionalStart().appendZoneOrOffsetId().optionalEnd()
        .optionalStart().appendOffset("+HHmmss", "Z").optionalEnd()
        .parseDefaulting(ChronoField.HOUR_OF_DAY, 0)
        .parseDefaulting(ChronoField.MINUTE_OF_HOUR, 0)
        .parseDefaulting(ChronoField.SECOND_OF_MINUTE, 0)
        .parseDefaulting(ChronoField.NANO_OF_SECOND, 0)
        .toFormatter()
        .withZone(zone);
  }

  @Override
  public boolean test(R record) {
    Long ts = record.timestamp();
    if (ts == null || ts < 0) {
      return false; // 비교 기준 없음 → 통과. NO_TIMESTAMP(-1) 포함
    }
    Instant event = parse(rawValue(record.value()));
    if (event == null) {
      return false; // Logstash 는 수신 시각을 넣어 "오늘" 이 된다 → 통과
    }
    LocalDate eventDay = day(event);
    LocalDate recordDay = day(Instant.ofEpochMilli(ts));
    if (maxPastDays == 0) {
      return !eventDay.equals(recordDay);
    }
    // 미래 날짜는 버린다. 과거는 N 일까지 통과: eventDay + N < recordDay 이면 버림.
    return eventDay.isAfter(recordDay) || eventDay.plusDays(maxPastDays).isBefore(recordDay);
  }

  private Object rawValue(Object value) {
    if (value instanceof Map<?, ?> map) {
      return map.get(field);
    }
    if (value instanceof Struct struct) {
      Field f = struct.schema().field(field);
      return f == null ? null : struct.get(f);
    }
    return null; // tombstone, 문자열 등
  }

  /** 문자열(ISO-8601 계열)과 {@link Date} 만 받는다. 숫자 등은 Logstash 처럼 못 읽는 값으로 본다. */
  Instant parse(Object raw) {
    if (raw instanceof Date date) {
      return date.toInstant();
    }
    if (raw instanceof String s) {
      String trimmed = s.trim();
      if (trimmed.isEmpty()) {
        return null;
      }
      try {
        return parser.parse(trimmed, Instant::from);
      } catch (DateTimeException e) {
        return null;
      }
    }
    return null;
  }

  private LocalDate day(Instant instant) {
    return LocalDate.ofInstant(instant, zone);
  }

  @Override
  public ConfigDef config() {
    return CONFIG_DEF;
  }

  @Override
  public void close() {
    // 상태 없음
  }

  @Override
  public String toString() {
    return "TimestampNotToday{field=" + field + ", maxPastDays=" + maxPastDays + ", zone=" + zone + "}";
  }
}
