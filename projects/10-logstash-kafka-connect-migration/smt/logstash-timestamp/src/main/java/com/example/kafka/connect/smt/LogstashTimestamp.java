package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.transforms.Transformation;

import java.time.DateTimeException;
import java.time.Instant;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeFormatterBuilder;
import java.time.temporal.ChronoField;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Date;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * payload 의 {@code @timestamp} 를 Logstash 가 ES 에 쓰던 문자열과 <b>같은 문자열</b>로 다시 쓴다.
 *
 * <h2>🔴 {@code precision} — 원래 Logstash 호스트의 버전에 맞춘다</h2>
 * 운영 Logstash 는 호스트마다 버전이 달라 같은 입력도 ES 에 다르게 써 왔다. 커넥터를 옮길 때
 * <b>그 파이프라인이 돌던 호스트의 버전</b>으로 고른다(기본값은 {@code millis}).
 *
 * <pre>
 * 입력                                   precision=millis (7.x)        precision=logstash8 (8.x)
 * 2026-11-10T08:03:34.921584116Z         …34.921Z                      …34.921584116Z
 * 2026-11-10T08:03:34.9215Z              …34.921Z                      …34.921500Z     (3/6/9 자리 묶음)
 * 2026-11-10T08:03:34.9215841Z           …34.921Z                      …34.921584100Z
 * 2026-11-10T08:05:25Z / .5Z / .600Z     …25.000Z / .500Z / .600Z      같음 (밀리초 단위면 3자리)
 * 2026-11-10T17:04:23.902+09:00          2026-11-10T08:04:23.902Z      같음 (UTC 변환)
 * (필드 없음)                            Kafka 레코드 시각(밀리초) → 두 모드 모두 3자리
 * </pre>
 * 위 표는 공식 이미지 logstash:7.10.2 / 8.9.1 에 {@code json_lines} codec 으로 같은 입력을 넣어 얻은 출력이다(2026-11-11).
 *
 * <ul>
 *   <li>7.x: {@code org.logstash.Timestamp} 가 Joda 로 읽어 밀리초 {@code DateTime} 으로 들고
 *       {@code ISODateTimeFormat.dateTime()} 으로 쓴다 → 항상 3자리, 밀리초 아래 <b>버림</b>.</li>
 *   <li>8.x: {@code Instant} 로 나노초까지 들고 {@code toString()} 이 {@code nano == 0 ? appendInstant(3) : ISO_INSTANT}
 *       다(8.9.1 소스). {@code ISO_INSTANT} 는 소수부를 3/6/9 자리로 맞춰 쓴다.</li>
 * </ul>
 *
 * <h2>필드가 없을 때</h2>
 * Logstash 는 수신 시각(wall clock)을 넣지만 이 SMT 는 <b>Kafka 레코드 타임스탬프</b>를 쓴다.
 * 현재 시각을 쓰면 재처리 때 값이 달라지고, 뒤의 {@code DateShardedTopic} 이 다른 index 로 보낸다.
 * 레코드 타임스탬프도 없으면 {@link DataException} 이다.
 * 레코드 시각은 밀리초라 두 모드 모두 3자리로 쓴다. Logstash 8.x 의 수신 시각은 나노초 9자리였으므로
 * ({@code 8.9.1} 실행: {@code 2026-11-11T03:00:47.359556087Z}) 이 경우는 자릿수가 Logstash 와 다르다 — 피할 수 없다.
 *
 * <h2>파싱 실패 ({@code on.invalid=logstash}, 기본값)</h2>
 * Logstash {@code Event} 생성자와 같게 처리한다({@code Event.java} 의 {@code TIMESTAMP_FAILURE_*}):
 * <ul>
 *   <li>원래 값을 {@code _@timestamp}({@code "_" + field})에 보존</li>
 *   <li>{@code tags} 에 {@code _timestampparsefailure} 추가</li>
 *   <li>{@code @timestamp} 는 대체 시각 — Logstash 는 현재 시각, 이 SMT 는 레코드 타임스탬프</li>
 * </ul>
 * 숫자(epoch)도 Logstash 는 실패로 본다({@code Event.parseTimestamp} 가 문자열·Timestamp·Date 만 받는다).
 * {@code on.invalid=fail} 이면 {@link DataException} 으로 죽는다(커넥터의 {@code errors.tolerance} 를 따른다).
 *
 * <h2>값 타입</h2>
 * <ul>
 *   <li>{@code Map}(schemaless JSON): 지원. 원본 Map 은 바꾸지 않고 복사본을 만든다(키 순서 유지)</li>
 *   <li>{@code null}(tombstone), Map 이 아닌 값(문자열 등): 그대로 통과</li>
 *   <li>{@code Struct}: <b>지원하지 않는다 — 예외.</b> 필드가 없을 때 채우려면 스키마를 바꿔야 하고,
 *       조용히 통과시키면 형식이 틀린 채 적재된다. {@code FixedSchemaJson} 과 쓸 때는 이 SMT 를 앞에 둔다</li>
 * </ul>
 *
 * <p>같은 레코드를 다시 처리하면 같은 값이 나온다. 이미 정규화된 값에 다시 적용해도 그대로다(멱등).
 *
 * <p>설정 예 (Logstash 8.x 호스트에서 돌던 applog 계열 — 수신 시각을 {@code consumer_timestamp} 에도 남긴다):
 * <pre>
 * transforms=ts,shard
 * transforms.ts.type=com.example.kafka.connect.smt.LogstashTimestamp$Value
 * transforms.ts.precision=logstash8
 * transforms.ts.copy.to=consumer_timestamp
 * transforms.shard.type=com.example.kafka.connect.smt.DateShardedTopic
 * transforms.shard.date.field=@timestamp
 * transforms.shard.timezone=UTC
 * transforms.shard.separator=-
 * </pre>
 */
public abstract class LogstashTimestamp<R extends ConnectRecord<R>> implements Transformation<R> {

  public static final String FIELD_CONFIG = "field";
  public static final String COPY_TO_CONFIG = "copy.to";
  public static final String ON_INVALID_CONFIG = "on.invalid";
  public static final String DEFAULT_TIMEZONE_CONFIG = "default.timezone";
  public static final String PRECISION_CONFIG = "precision";

  /** Logstash 7.x: 밀리초 3자리, 버림. */
  public static final String PRECISION_MILLIS = "millis";
  /** Logstash 8.x: 나노초 보존, ISO_INSTANT(3/6/9 자리), 소수부 0 이면 .000. */
  public static final String PRECISION_LOGSTASH8 = "logstash8";

  /** Logstash {@code Event.TIMESTAMP_FAILURE_TAG}. */
  public static final String FAILURE_TAG = "_timestampparsefailure";
  public static final String TAGS_FIELD = "tags";

  private static final String ON_INVALID_LOGSTASH = "logstash";
  private static final String ON_INVALID_FAIL = "fail";

  /** 소수부 정확히 3자리. 7.x 출력이자 8.x 의 nano == 0 출력. */
  private static final DateTimeFormatter MILLIS_OUTPUT = new DateTimeFormatterBuilder().appendInstant(3).toFormatter();

  private static final ConfigDef CONFIG_DEF = new ConfigDef()
      .define(
          FIELD_CONFIG,
          Type.STRING,
          "@timestamp",
          Importance.HIGH,
          "정규화할 값 필드. 파싱 실패 시 원래 값은 '_' + 이 이름 필드에 보존한다.")
      .define(
          COPY_TO_CONFIG,
          Type.STRING,
          "",
          Importance.MEDIUM,
          "정규화한 값을 같은 형식으로 한 번 더 쓸 필드(예: consumer_timestamp). 비우면 쓰지 않는다. "
              + "이미 있으면 덮어쓴다.")
      .define(
          ON_INVALID_CONFIG,
          Type.STRING,
          ON_INVALID_LOGSTASH,
          ConfigDef.ValidString.in(ON_INVALID_LOGSTASH, ON_INVALID_FAIL),
          Importance.MEDIUM,
          "값이 있는데 시각으로 읽지 못할 때: logstash(원값을 _<field> 에 보존 + tags 에 "
              + "_timestampparsefailure + 레코드 타임스탬프로 대체) 또는 fail(예외).")
      .define(
          PRECISION_CONFIG,
          Type.STRING,
          PRECISION_MILLIS,
          ConfigDef.ValidString.in(PRECISION_MILLIS, PRECISION_LOGSTASH8),
          Importance.HIGH,
          "출력 소수부. millis(Logstash 7.x: 밀리초 3자리, 버림) 또는 logstash8(Logstash 8.x: 나노초 보존, "
              + "ISO_INSTANT 3/6/9 자리). 커넥터가 대체하는 파이프라인이 돌던 Logstash 호스트의 버전에 맞춘다.")
      .define(
          DEFAULT_TIMEZONE_CONFIG,
          Type.STRING,
          "UTC",
          Importance.LOW,
          "오프셋이 없는 문자열(예: 2026-11-10T08:00:00)을 해석할 시간대. "
              + "Logstash 는 JVM 기본 시간대를 쓴다.");

  private String field;
  private String failureField;
  private String copyTo;
  private boolean failOnInvalid;
  private DateTimeFormatter parser;
  private boolean logstash8;

  @Override
  public void configure(Map<String, ?> configs) {
    var values = CONFIG_DEF.parse(configs);
    field = ((String) values.get(FIELD_CONFIG)).trim();
    if (field.isEmpty()) {
      throw new ConfigException(FIELD_CONFIG, field, "필드 이름이 비어 있다.");
    }
    failureField = "_" + field;
    copyTo = ((String) values.get(COPY_TO_CONFIG)).trim();
    if (copyTo.equals(field)) {
      throw new ConfigException(COPY_TO_CONFIG, copyTo, "field 와 같은 이름이다.");
    }
    failOnInvalid = ON_INVALID_FAIL.equals(values.get(ON_INVALID_CONFIG));
    logstash8 = PRECISION_LOGSTASH8.equals(values.get(PRECISION_CONFIG));

    String tz = ((String) values.get(DEFAULT_TIMEZONE_CONFIG)).trim();
    ZoneId zone;
    try {
      zone = ZoneId.of(tz);
    } catch (DateTimeException e) {
      throw new ConfigException(DEFAULT_TIMEZONE_CONFIG, tz, "알 수 없는 시간대다.");
    }
    parser = lenientIso(zone);
  }

  /**
   * Logstash 8.x {@code Timestamp.LENIENT_ISO_DATE_TIME_FORMATTER} 와 같은 구성이다 — 7.x Joda
   * {@code dateTimeParser()} 를 흉내 내려고 만든 것이다. 날짜 필수, {@code T} 시각·오프셋 선택.
   * 소수부는 9자리까지 읽는다.
   */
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
  public R apply(R record) {
    Object value = record.value();
    if (value == null) {
      return record; // tombstone
    }
    if (value instanceof Struct) {
      throw new DataException(
          "LogstashTimestamp 는 Struct 값을 지원하지 않는다(schemaless JSON Map 만). "
              + "FixedSchemaJson 과 함께 쓰면 이 SMT 를 앞에 둔다.");
    }
    if (!(value instanceof Map<?, ?> map)) {
      return record;
    }

    Map<String, Object> out = new LinkedHashMap<>(map.size() + 3);
    for (Map.Entry<?, ?> e : map.entrySet()) {
      out.put(String.valueOf(e.getKey()), e.getValue());
    }

    Object raw = out.get(field);
    Instant instant = raw == null ? null : parse(raw);
    if (instant == null) {
      if (raw != null) {
        if (failOnInvalid) {
          throw new DataException("'" + field + "' 를 시각으로 읽지 못했다: " + raw);
        }
        out.put(failureField, raw);
        out.put(TAGS_FIELD, withTag(out.get(TAGS_FIELD)));
      }
      instant = recordInstant(record);
    }

    String formatted = logstash8 ? formatLogstash8(instant) : format(instant);
    out.put(field, formatted);
    if (!copyTo.isEmpty()) {
      out.put(copyTo, formatted);
    }

    return record.newRecord(
        record.topic(),
        record.kafkaPartition(),
        record.keySchema(),
        record.key(),
        record.valueSchema(),
        out,
        record.timestamp(),
        record.headers());
  }

  /** 문자열(ISO-8601 계열)과 {@link Date} 만 받는다. 숫자 등은 Logstash 처럼 실패로 본다. */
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

  /** Logstash 7.x: UTC, 밀리초 3자리, 밀리초 아래는 버림. */
  static String format(Instant instant) {
    return MILLIS_OUTPUT.format(instant.truncatedTo(ChronoUnit.MILLIS));
  }

  /** Logstash 8.x {@code Timestamp.toString()} 과 같은 식. */
  static String formatLogstash8(Instant instant) {
    return (instant.getNano() == 0 ? MILLIS_OUTPUT : DateTimeFormatter.ISO_INSTANT).format(instant);
  }

  private Instant recordInstant(R record) {
    Long ts = record.timestamp();
    if (ts == null || ts < 0) {
      // NO_TIMESTAMP(-1) 도 레코드 시각이 없는 것이다.
      throw new DataException(
          "'" + field + "' 를 쓸 수 없고 Kafka 레코드 타임스탬프도 없다. 현재 시각은 쓰지 않는다(재처리 결정론).");
    }
    return Instant.ofEpochMilli(ts);
  }

  /** Logstash {@code Event.tag} 와 같게: 없으면 [tag], 문자열이면 [s, tag], 목록이면 중복 없이 추가. */
  private static Object withTag(Object tags) {
    List<Object> list = new ArrayList<>();
    if (tags instanceof Collection<?> c) {
      list.addAll(c);
    } else if (tags != null) {
      list.add(tags);
    }
    if (!list.contains(FAILURE_TAG)) {
      list.add(FAILURE_TAG);
    }
    return list;
  }

  @Override
  public ConfigDef config() {
    return CONFIG_DEF;
  }

  @Override
  public void close() {
    // 상태 없음
  }

  /** value 의 {@code @timestamp} 를 정규화한다. key 변환은 제공하지 않는다. */
  public static class Value<R extends ConnectRecord<R>> extends LogstashTimestamp<R> {
  }
}
