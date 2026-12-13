package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.data.Timestamp;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.transforms.Transformation;

import java.math.BigDecimal;
import java.math.BigInteger;
import java.time.LocalDateTime;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeParseException;
import java.util.ArrayList;
import java.util.Date;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;

/**
 * schemaless JSON(Map) 레코드에 **커넥터 설정으로 선언한 고정 스키마**를 입혀 Connect Struct 를 만든다.
 *
 * <p>선언되지 않은 필드는 전부 하나의 JSON 문자열 컬럼({@code overflow.field})으로 접는다. 따라서
 * 새 필드가 들어와도 <b>Parquet 스키마가 바뀌지 않는다</b> — 파일 경계가 생기지 않으므로 조회 시
 * 컬럼이 사라지는 문제(리더가 파일별 스키마를 다르게 고르는 문제)가 구조적으로 발생하지 않는다.</p>
 *
 * <p><b>봉투(producer envelope) 방식과의 차이</b>: 봉투는 스키마를 메시지마다 실어 보내 크기가 커진다
 * (실측 303B → 793B). 이 SMT 는 스키마를 커넥터 설정에 두므로 <b>Kafka 메시지 크기가 그대로다</b>.
 * 토픽 원본은 손대지 않으므로 같은 토픽을 ES 가 schemaless 로 읽는 것과 공존한다.</p>
 *
 * <p><b>UnknownFieldsToJson 과의 차이</b>: 저쪽은 Map 을 Map 으로 접기만 해서 Connect Schema 가 없다
 * (Parquet 은 Schema 가 필수라 {@code SchemaProjectorException} 이 난다). 이 SMT 는 Schema+Struct 를
 * 만들어 Parquet 경로에 바로 쓸 수 있다.</p>
 *
 * <p>설정 예:
 * <pre>
 * transforms=fixschema
 * transforms.fixschema.type=com.example.kafka.connect.smt.FixedSchemaJson$Value
 * transforms.fixschema.fields=timestamp:string,level:string,user_id:int64,latency_ms:double
 * transforms.fixschema.overflow.field=raw_json
 * </pre>
 *
 * <p><b>중첩 객체와 시각</b>: {@code struct<...>} 는 중첩 객체(Map)를 Struct 로, {@code timestamp} 는
 * 시각 문자열을 Connect Timestamp 로 바꾼다. BigQuery 싱크에서 각각 RECORD, TIMESTAMP 컬럼이 된다.
 * <pre>
 * transforms.fixschema.fields=server_time:timestamp,ad_id:int64,params:struct&lt;click_key:string,o_id:int64&gt;
 * </pre>
 * <ul>
 *   <li>struct 안에 선언하지 않은 하위 필드는 최상위와 같이 overflow 로 간다(overflow.field 가 비면 버린다).</li>
 *   <li>timestamp 는 ISO-8601 문자열({@code 2026-11-25T10:00:00.123+09:00}, {@code ...Z}, 구분자 공백, offset 없으면 UTC)과
 *       {@code java.util.Date} 를 받는다. schemaless 값에 InsertField 가 넣는 timestamp.field 는 epoch ms(Long)라 int64 로 선언한다. Connect Timestamp 는 밀리초 단위라
 *       그 아래 자릿수는 버린다. 숫자(epoch)는 받지 않는다.</li>
 *   <li>배열(REPEATED)은 지원하지 않는다.</li>
 * </ul>
 *
 * <p><b>타입이 맞지 않는 값</b>: {@code on.mismatch=null}(기본)이면 그 필드만 null 로 두고 원본은 overflow 에 남긴다.
 * {@code on.mismatch=fail} 이면 {@link DataException} 을 던진다 — 커넥터의 {@code errors.tolerance=all} 과 DLQ 설정이 있으면
 * 레코드 전체가 DLQ 로 간다. Logstash google_bigquery 출력의 {@code skip_invalid_rows}(행을 버림)를 재현할 때 쓴다.
 * fail 에서는 문자열 컬럼에 객체·배열이 와도 실패로 본다(BigQuery 가 거부하는 값이다).</p>
 */
public class FixedSchemaJson<R extends ConnectRecord<R>> implements Transformation<R> {

  public static final String FIELDS_CONFIG = "fields";
  public static final String OVERFLOW_FIELD_CONFIG = "overflow.field";
  public static final String SCHEMA_NAME_CONFIG = "schema.name";
  public static final String COERCE_CONFIG = "coerce";
  public static final String ON_MISMATCH_CONFIG = "on.mismatch";

  static final String MISMATCH_NULL = "null";
  static final String MISMATCH_FAIL = "fail";

  /** 스키마 인스턴스를 하나로 고정한다. 레코드마다 새로 만들면 Schema.equals() 비교 비용과 파일 분할이 생긴다. */
  private static final Schema OPTIONAL_TIMESTAMP_SCHEMA = Timestamp.builder().optional().build();

  private static final ConfigDef CONFIG_DEF = new ConfigDef()
      .define(
          FIELDS_CONFIG,
          Type.STRING,
          ConfigDef.NO_DEFAULT_VALUE,
          Importance.HIGH,
          "고정 컬럼을 `이름:타입` 쌍의 쉼표 목록으로 선언한다. "
              + "타입은 string|int32|int64|float32|double|boolean|timestamp|struct<이름:타입,...>. "
              + "예: timestamp:string,user_id:int64,params:struct<click_key:string>")
      .define(
          OVERFLOW_FIELD_CONFIG,
          Type.STRING,
          "raw_json",
          Importance.HIGH,
          "선언되지 않은 필드를 담을 JSON 문자열 컬럼 이름. 비우면 미선언 필드를 버린다.")
      .define(
          SCHEMA_NAME_CONFIG,
          Type.STRING,
          "logline",
          Importance.LOW,
          "생성할 Connect Schema 의 이름.")
      .define(
          COERCE_CONFIG,
          Type.BOOLEAN,
          true,
          Importance.MEDIUM,
          "true 면 문자열 \"123\" 을 int64 로 파싱하는 등 관대하게 변환한다. "
              + "변환 실패 시 해당 필드만 null 이 되고 원본 값은 overflow 에 보존된다.")
      .define(
          ON_MISMATCH_CONFIG,
          Type.STRING,
          MISMATCH_NULL,
          ConfigDef.ValidString.in(MISMATCH_NULL, MISMATCH_FAIL),
          Importance.MEDIUM,
          "선언한 타입으로 못 바꾼 값의 처리. null: 그 필드만 null(원본은 overflow). "
              + "fail: DataException 을 던진다(errors.tolerance=all + DLQ 면 레코드가 DLQ 로 간다).");

  private String overflowField;
  private boolean coerce;
  private boolean failOnMismatch;
  private Schema schema;
  /** 선언 순서를 유지해야 Parquet 컬럼 순서가 안정적이다. */
  private Map<String, FieldType> declared = new LinkedHashMap<>();

  /** 선언한 필드 하나의 타입. struct 면 children 이 있고, timestamp 면 timestamp=true 다. */
  static final class FieldType {
    final Schema.Type type;
    final boolean timestamp;
    final Map<String, FieldType> children;
    final Schema schema;

    private FieldType(Schema.Type type, boolean timestamp, Map<String, FieldType> children, Schema schema) {
      this.type = type;
      this.timestamp = timestamp;
      this.children = children;
      this.schema = schema;
    }

    static FieldType scalar(Schema.Type type) {
      return new FieldType(type, false, null, optionalOf(type));
    }

    static FieldType timestamp() {
      return new FieldType(Schema.Type.INT64, true, null, OPTIONAL_TIMESTAMP_SCHEMA);
    }

    static FieldType struct(Map<String, FieldType> children) {
      SchemaBuilder builder = SchemaBuilder.struct().optional();
      children.forEach((name, child) -> builder.field(name, child.schema));
      return new FieldType(Schema.Type.STRUCT, false, children, builder.build());
    }

    String describe() {
      if (timestamp) {
        return "timestamp";
      }
      return type.getName();
    }
  }

  @Override
  public void configure(Map<String, ?> configs) {
    var values = CONFIG_DEF.parse(configs);
    String raw = (String) values.get(FIELDS_CONFIG);
    overflowField = ((String) values.get(OVERFLOW_FIELD_CONFIG)).trim();
    coerce = (Boolean) values.get(COERCE_CONFIG);
    failOnMismatch = MISMATCH_FAIL.equals(values.get(ON_MISMATCH_CONFIG));
    String schemaName = (String) values.get(SCHEMA_NAME_CONFIG);

    declared = parseFields(raw);
    if (declared.isEmpty()) {
      throw new ConfigException(FIELDS_CONFIG, raw, "최소 한 개의 필드를 선언해야 한다.");
    }
    if (declared.containsKey(overflowField)) {
      throw new ConfigException(
          OVERFLOW_FIELD_CONFIG, overflowField, "overflow.field 는 fields 에 포함할 수 없다.");
    }

    // 스키마는 configure 시점에 한 번만 만든다. 레코드마다 새로 만들면
    // Aiven 커넥터가 Schema.equals() 로 파일을 끊어 파일이 폭증한다.
    SchemaBuilder builder = SchemaBuilder.struct().name(schemaName);
    declared.forEach((name, type) -> builder.field(name, type.schema));
    if (!overflowField.isEmpty()) {
      builder.field(overflowField, Schema.OPTIONAL_STRING_SCHEMA);
    }
    schema = builder.build();
  }

  @Override
  @SuppressWarnings("unchecked")
  public R apply(R record) {
    Object value = record.value();
    if (!(value instanceof Map<?, ?>)) {
      // schemas.enable=true 로 이미 Struct 가 온 경우 등은 그대로 통과시킨다.
      return record;
    }

    Map<String, Object> input = (Map<String, Object>) value;
    Struct struct = new Struct(schema);
    // 키 정렬 — 같은 입력이면 같은 overflow 문자열이 나와야 재처리가 결정론적이다.
    Map<String, Object> overflow = new TreeMap<>();

    for (Map.Entry<String, Object> entry : input.entrySet()) {
      // TreeMap 은 null 키에 NPE 를 던진다. 비정형 Map 이 와도 태스크가 죽지 않게 정규화한다.
      String key = String.valueOf(entry.getKey());
      Object raw = entry.getValue();
      FieldType target = declared.get(key);
      if (target == null) {
        overflow.put(key, raw);
        continue;
      }
      // struct 안에서 컬럼으로 못 간 하위 값(미선언·변환 실패)을 모은다.
      Map<String, Object> leftover = target.children != null ? new TreeMap<>() : null;
      Object converted = convert(key, raw, target, leftover);
      if (converted == null && raw != null) {
        // 선언한 타입으로 못 바꾼 값은 잃지 않고 overflow 에 남긴다.
        overflow.put(key, raw);
      } else if (leftover != null && !leftover.isEmpty()) {
        overflow.put(key, leftover);
      }
      struct.put(key, converted);
    }

    if (!overflowField.isEmpty()) {
      struct.put(overflowField, overflow.isEmpty() ? null : JsonWriter.write(overflow));
    }

    return record.newRecord(
        record.topic(),
        record.kafkaPartition(),
        record.keySchema(),
        record.key(),
        schema,
        struct,
        record.timestamp(),
        record.headers());
  }

  /**
   * 값 하나를 선언한 타입으로 바꾼다. 못 바꾸면 on.mismatch 에 따라 null 을 돌려주거나 예외를 던진다.
   *
   * @param path 오류 메시지에 쓸 필드 경로(예: params.o_id)
   * @param leftover target 이 struct 일 때 컬럼으로 못 간 하위 값을 담을 곳. struct 가 아니면 null
   */
  private Object convert(String path, Object raw, FieldType target, Map<String, Object> leftover) {
    if (raw == null) {
      return null;
    }
    Object converted;
    if (target.children != null) {
      converted = raw instanceof Map<?, ?> ? convertStruct(path, (Map<?, ?>) raw, target, leftover) : null;
    } else if (target.timestamp) {
      converted = convertTimestamp(raw);
    } else if (failOnMismatch && isContainer(raw)) {
      // null 모드는 문자열 컬럼에 객체·배열을 JSON 문자열로 넣는다(기존 동작). fail 모드는 BigQuery 와 같이 거부한다.
      converted = null;
    } else {
      converted = convertScalar(raw, target.type);
    }
    if (converted == null && failOnMismatch) {
      // 값은 메시지에 넣지 않는다. DLQ 헤더와 로그에 남는 문자열이라 식별자가 섞일 수 있다.
      throw new DataException(
          "FixedSchemaJson: 필드 '" + path + "' 의 값(" + raw.getClass().getSimpleName() + ")을 "
              + target.describe() + " 로 바꿀 수 없다.");
    }
    return converted;
  }

  private Struct convertStruct(String path, Map<?, ?> raw, FieldType target, Map<String, Object> leftover) {
    Struct struct = new Struct(target.schema);
    for (Map.Entry<?, ?> entry : raw.entrySet()) {
      String key = String.valueOf(entry.getKey());
      Object value = entry.getValue();
      FieldType child = target.children.get(key);
      if (child == null) {
        leftover.put(key, value);
        continue;
      }
      Map<String, Object> childLeftover = child.children != null ? new TreeMap<>() : null;
      Object converted = convert(path + "." + key, value, child, childLeftover);
      if (converted == null && value != null) {
        leftover.put(key, value);
      } else if (childLeftover != null && !childLeftover.isEmpty()) {
        leftover.put(key, childLeftover);
      }
      struct.put(key, converted);
    }
    return struct;
  }

  private static boolean isContainer(Object raw) {
    return raw instanceof Map<?, ?> || raw instanceof List<?> || raw instanceof Object[];
  }

  /**
   * 시각 값을 Connect Timestamp(java.util.Date, 밀리초)로 바꾼다. 못 바꾸면 null.
   * 문자열은 ISO-8601 이다: 날짜와 시각 사이는 T 또는 공백, offset 은 +09:00 / Z / " UTC" / 없음(UTC).
   */
  private static Date convertTimestamp(Object raw) {
    if (raw instanceof Date) {
      return (Date) raw;
    }
    if (!(raw instanceof String)) {
      return null;
    }
    String text = ((String) raw).trim();
    if (text.endsWith(" UTC")) {
      text = text.substring(0, text.length() - 4) + "Z";
    }
    if (text.length() > 10 && text.charAt(10) == ' ') {
      text = text.substring(0, 10) + 'T' + text.substring(11);
    }
    try {
      return Date.from(OffsetDateTime.parse(text).toInstant());
    } catch (DateTimeParseException e) {
      // offset 이 없는 형식일 수 있다. 아래에서 UTC 로 읽는다.
    }
    try {
      return Date.from(LocalDateTime.parse(text).toInstant(ZoneOffset.UTC));
    } catch (DateTimeParseException e) {
      return null;
    }
  }

  private Object convertScalar(Object raw, Schema.Type target) {
    try {
      switch (target) {
        case STRING:
          return raw instanceof String ? raw : JsonWriter.scalarToString(raw);
        case BOOLEAN:
          if (raw instanceof Boolean) {
            return raw;
          }
          // Boolean.parseBoolean 은 "yes"/"invalid" 를 조용히 false 로 만든다.
          // 그러면 원본이 overflow 로 넘어가지 못하고 잘못된 값이 남으므로 직접 판정한다.
          if (coerce && raw instanceof String) {
            String s = ((String) raw).trim();
            if ("true".equalsIgnoreCase(s)) {
              return Boolean.TRUE;
            }
            if ("false".equalsIgnoreCase(s)) {
              return Boolean.FALSE;
            }
          }
          return null;
        case INT32:
          // intValue() 는 범위를 넘으면 예외 없이 잘라낸다(3_000_000_000L -> 음수).
          // 실수는 소수부를 버린다. 둘 다 원본을 잃으므로 정확히 표현 가능할 때만 받는다.
          if (raw instanceof Number) {
            Long exact = exactLong((Number) raw);
            if (exact == null || exact < Integer.MIN_VALUE || exact > Integer.MAX_VALUE) {
              return null;
            }
            return exact.intValue();
          }
          return coerce && raw instanceof String ? Integer.valueOf(((String) raw).trim()) : null;
        case INT64:
          if (raw instanceof Number) {
            return exactLong((Number) raw);
          }
          return coerce && raw instanceof String ? Long.valueOf(((String) raw).trim()) : null;
        case FLOAT32:
          if (raw instanceof Number) {
            return ((Number) raw).floatValue();
          }
          return coerce && raw instanceof String ? Float.valueOf(((String) raw).trim()) : null;
        case FLOAT64:
          if (raw instanceof Number) {
            return ((Number) raw).doubleValue();
          }
          return coerce && raw instanceof String ? Double.valueOf(((String) raw).trim()) : null;
        default:
          return null;
      }
    } catch (NumberFormatException e) {
      // 값을 버리지 않는다 — 호출부가 overflow 로 넘긴다.
      return null;
    }
  }

  /**
   * 정수 타입에 손실 없이 담을 수 있을 때만 long 을 돌려준다.
   * 실수(123.99)나 표현 불가한 값은 null 을 돌려주어 호출부가 원본을 overflow 로 보내게 한다.
   */
  private static Long exactLong(Number number) {
    if (number instanceof Byte || number instanceof Short
        || number instanceof Integer || number instanceof Long) {
      return number.longValue();
    }
    // BigInteger/BigDecimal 은 double 을 거치면 값이 조용히 바뀐다
    // (9007199254740993 -> ...992). 십진 표현 그대로 판정한다.
    if (number instanceof BigInteger) {
      try {
        return ((BigInteger) number).longValueExact();
      } catch (ArithmeticException e) {
        return null;
      }
    }
    if (number instanceof BigDecimal) {
      try {
        return ((BigDecimal) number).longValueExact();
      } catch (ArithmeticException e) {
        return null;
      }
    }
    double d = number.doubleValue();
    if (Double.isNaN(d) || Double.isInfinite(d) || d != Math.floor(d)) {
      return null;
    }
    // double 은 2^53 을 넘으면 정수를 정확히 표현하지 못한다. 경계 밖은 원본을 보존한다.
    if (Math.abs(d) > 9007199254740992d) {
      return null;
    }
    return (long) d;
  }

  private static Schema optionalOf(Schema.Type type) {
    switch (type) {
      case STRING:
        return Schema.OPTIONAL_STRING_SCHEMA;
      case BOOLEAN:
        return Schema.OPTIONAL_BOOLEAN_SCHEMA;
      case INT32:
        return Schema.OPTIONAL_INT32_SCHEMA;
      case INT64:
        return Schema.OPTIONAL_INT64_SCHEMA;
      case FLOAT32:
        return Schema.OPTIONAL_FLOAT32_SCHEMA;
      case FLOAT64:
        return Schema.OPTIONAL_FLOAT64_SCHEMA;
      default:
        throw new ConfigException("지원하지 않는 타입: " + type);
    }
  }

  private static Map<String, FieldType> parseFields(String raw) {
    Map<String, FieldType> parsed = new LinkedHashMap<>();
    if (raw == null || raw.trim().isEmpty()) {
      return parsed;
    }
    for (String item : splitTopLevel(raw)) {
      String entry = item.trim();
      if (entry.isEmpty()) {
        continue;
      }
      int sep = entry.indexOf(':');
      if (sep < 0) {
        throw new ConfigException(FIELDS_CONFIG, entry, "`이름:타입` 형식이어야 한다.");
      }
      String name = entry.substring(0, sep).trim();
      String type = entry.substring(sep + 1).trim();
      if (name.isEmpty()) {
        throw new ConfigException(FIELDS_CONFIG, entry, "필드 이름이 비어 있다.");
      }
      parsed.put(name, toFieldType(type, entry));
    }
    return parsed;
  }

  /** 쉼표로 나누되 struct<...> 안의 쉼표는 건너뛴다. */
  private static List<String> splitTopLevel(String raw) {
    List<String> items = new ArrayList<>();
    int depth = 0;
    int start = 0;
    for (int i = 0; i < raw.length(); i++) {
      char c = raw.charAt(i);
      if (c == '<') {
        depth++;
      } else if (c == '>') {
        depth--;
        if (depth < 0) {
          throw new ConfigException(FIELDS_CONFIG, raw, "`>` 가 `<` 보다 많다.");
        }
      } else if (c == ',' && depth == 0) {
        items.add(raw.substring(start, i));
        start = i + 1;
      }
    }
    if (depth != 0) {
      throw new ConfigException(FIELDS_CONFIG, raw, "struct<...> 의 `<` 가 닫히지 않았다.");
    }
    items.add(raw.substring(start));
    return items;
  }

  private static FieldType toFieldType(String type, String entry) {
    String lower = type.toLowerCase();
    if (lower.startsWith("struct<") && lower.endsWith(">")) {
      // 하위 필드 이름은 대소문자를 그대로 둔다.
      Map<String, FieldType> children = parseFields(type.substring("struct<".length(), type.length() - 1));
      if (children.isEmpty()) {
        throw new ConfigException(FIELDS_CONFIG, entry, "struct 는 하위 필드를 한 개 이상 선언해야 한다.");
      }
      return FieldType.struct(children);
    }
    if ("timestamp".equals(lower)) {
      return FieldType.timestamp();
    }
    return FieldType.scalar(toType(lower, entry));
  }

  private static Schema.Type toType(String type, String entry) {
    switch (type) {
      case "string":
        return Schema.Type.STRING;
      case "boolean":
        return Schema.Type.BOOLEAN;
      case "int32":
      case "int":
        return Schema.Type.INT32;
      case "int64":
      case "long":
        return Schema.Type.INT64;
      case "float32":
      case "float":
        return Schema.Type.FLOAT32;
      case "float64":
      case "double":
        return Schema.Type.FLOAT64;
      default:
        throw new ConfigException(
            FIELDS_CONFIG, entry, "알 수 없는 타입: " + type
                + " (string|int32|int64|float32|double|boolean|timestamp|struct<...>)");
    }
  }

  @Override
  public ConfigDef config() {
    return CONFIG_DEF;
  }

  @Override
  public void close() {
    // no-op
  }

  /**
   * Key 변환은 지원하지 않는다.
   *
   * <p>SMT 관례상 {@code $Key} 는 record key 를 바꿀 것으로 기대되는데 이 구현은 value 만 다룬다.
   * 이름만 보고 설정하면 key 는 그대로인 채 value 가 바뀌므로, 조용히 오동작하는 대신 즉시 실패시킨다.</p>
   */
  public static class Key<R extends ConnectRecord<R>> extends FixedSchemaJson<R> {
    @Override
    public R apply(R record) {
      throw new UnsupportedOperationException(
          "FixedSchemaJson 은 key 변환을 지원하지 않는다. $Value 를 쓸 것.");
    }
  }

  public static class Value<R extends ConnectRecord<R>> extends FixedSchemaJson<R> {
  }

  /** 의존성을 늘리지 않으려고 최소 JSON 직렬화기를 직접 둔다. */
  static final class JsonWriter {
    private JsonWriter() {}

    static String write(Map<String, Object> map) {
      StringBuilder sb = new StringBuilder("{");
      boolean first = true;
      for (Map.Entry<String, Object> e : map.entrySet()) {
        if (!first) {
          sb.append(',');
        }
        first = false;
        quote(sb, e.getKey());
        sb.append(':');
        writeValue(sb, e.getValue());
      }
      return sb.append('}').toString();
    }

    static String scalarToString(Object value) {
      StringBuilder sb = new StringBuilder();
      writeValue(sb, value);
      String s = sb.toString();
      // 문자열 컬럼에 넣을 때 따옴표까지 들어가면 안 된다.
      if (value instanceof String && s.length() >= 2) {
        return (String) value;
      }
      return s;
    }

    @SuppressWarnings("unchecked")
    private static void writeValue(StringBuilder sb, Object value) {
      if (value == null) {
        sb.append("null");
      } else if (value instanceof String) {
        quote(sb, (String) value);
      } else if (value instanceof Number || value instanceof Boolean) {
        sb.append(value);
      } else if (value instanceof Map<?, ?>) {
        // 중첩 객체도 키를 정렬해 결정론성을 유지한다.
        Map<String, Object> nested = new TreeMap<>();
        ((Map<?, ?>) value).forEach((k, v) -> nested.put(String.valueOf(k), v));
        sb.append(write(nested));
      } else if (value instanceof List<?>) {
        sb.append('[');
        List<Object> list = (List<Object>) value;
        for (int i = 0; i < list.size(); i++) {
          if (i > 0) {
            sb.append(',');
          }
          writeValue(sb, list.get(i));
        }
        sb.append(']');
      } else if (value instanceof Object[]) {
        writeValue(sb, List.of((Object[]) value));
      } else {
        quote(sb, String.valueOf(value));
      }
    }

    private static void quote(StringBuilder sb, String s) {
      sb.append('"');
      for (int i = 0; i < s.length(); i++) {
        char c = s.charAt(i);
        switch (c) {
          case '"':
            sb.append("\\\"");
            break;
          case '\\':
            sb.append("\\\\");
            break;
          case '\n':
            sb.append("\\n");
            break;
          case '\r':
            sb.append("\\r");
            break;
          case '\t':
            sb.append("\\t");
            break;
          default:
            if (c < 0x20) {
              sb.append(String.format("\\u%04x", (int) c));
            } else {
              sb.append(c);
            }
        }
      }
      sb.append('"');
    }
  }

}
