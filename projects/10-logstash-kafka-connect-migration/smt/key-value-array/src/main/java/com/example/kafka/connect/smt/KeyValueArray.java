package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.transforms.Transformation;

import java.math.BigDecimal;
import java.math.BigInteger;
import java.time.Instant;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.function.LongSupplier;

/**
 * schemaless JSON(Map) 레코드의 지정 필드(Map)를 key/value 배열로 바꾼다.
 *
 * <pre>
 * 입력  "info": {"slug": "ai", "code": 204, "ok": true}
 * 출력  "info": [{"key":"slug","value":{"string_value":"ai"}},
 *                {"key":"code","value":{"int_value":204}},
 *                {"key":"ok",  "value":{"boolean_value":true}}]
 * </pre>
 *
 * <p>Logstash applog 의 ruby 필터를 그대로 옮긴 것이다. 규칙도 같다.</p>
 * <ul>
 *   <li>값이 null 이면 그 key 는 뺀다 ({@code next if v.nil?})</li>
 *   <li>Boolean → boolean_value, 정수 → int_value, 실수 → float_value, 문자열 → string_value</li>
 *   <li>그 밖(중첩 Map·List)은 문자열로 바꿔 string_value. 형식은 {@code nested.format} 으로 고른다.
 *       기본 ruby 는 Ruby {@code to_s} 결과({@code {"name"=>"Chrome"}})와 같게 만든다 —
 *       기존 Logstash 산출물과 값이 같아야 하류 쿼리가 그대로 동작한다.</li>
 *   <li>대상 필드가 Map 이 아니면(없음·null·이미 배열) 손대지 않는다</li>
 * </ul>
 *
 * <p>{@code timestamp.fields} 에 적은 필드에는 변환 시각(UTC, ms)을 ISO-8601 로 넣는다.
 * Logstash 가 붙이던 {@code @timestamp} / {@code consumer_timestamp}(= consume 시각)를 재현한다.</p>
 *
 * <p>⚠️ key 순서: JsonConverter(schemaless)는 객체를 HashMap 으로 만든다. 그래서 배열 순서가
 * 원본 JSON 의 key 순서와 다를 수 있다. BigQuery 에서 key 로 찾는 한 영향이 없다.</p>
 *
 * <p>설정 예:
 * <pre>
 * transforms=kv
 * transforms.kv.type=com.example.kafka.connect.smt.KeyValueArray
 * transforms.kv.fields=info,device,user,app
 * transforms.kv.nested.format=ruby
 * transforms.kv.timestamp.fields=@timestamp,consumer_timestamp
 * </pre>
 */
public class KeyValueArray<R extends ConnectRecord<R>> implements Transformation<R> {

  public static final String FIELDS_CONFIG = "fields";
  public static final String NESTED_FORMAT_CONFIG = "nested.format";
  public static final String TIMESTAMP_FIELDS_CONFIG = "timestamp.fields";

  static final String KEY = "key";
  static final String VALUE = "value";
  static final String INT_VALUE = "int_value";
  static final String FLOAT_VALUE = "float_value";
  static final String BOOLEAN_VALUE = "boolean_value";
  static final String STRING_VALUE = "string_value";

  /** Logstash @timestamp 와 같은 모양: 2026-11-10T00:00:39.350Z */
  private static final DateTimeFormatter ISO_MILLIS =
      DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'").withZone(ZoneOffset.UTC);

  private static final ConfigDef CONFIG_DEF = new ConfigDef()
      .define(FIELDS_CONFIG, Type.LIST, ConfigDef.NO_DEFAULT_VALUE, Importance.HIGH,
          "key/value 배열로 바꿀 최상위 필드 목록. 예: info,device,user,app")
      .define(NESTED_FORMAT_CONFIG, Type.STRING, "ruby",
          ConfigDef.ValidString.in("ruby", "json"), Importance.MEDIUM,
          "중첩 Map/List 를 string_value 로 넣을 때의 형식. "
              + "ruby = Logstash 와 같은 Ruby to_s({\"k\"=>1}), json = JSON 문자열({\"k\":1}).")
      .define(TIMESTAMP_FIELDS_CONFIG, Type.LIST, "", Importance.LOW,
          "변환 시각(UTC ISO-8601, ms)을 넣을 필드 목록. 비우면 넣지 않는다. 예: @timestamp,consumer_timestamp");

  private List<String> fields;
  private boolean rubyNested;
  private List<String> timestampFields;
  private final LongSupplier clock;

  public KeyValueArray() {
    this(System::currentTimeMillis);
  }

  /** 테스트에서 시각을 고정하기 위한 생성자. */
  KeyValueArray(LongSupplier clock) {
    this.clock = clock;
  }

  @Override
  @SuppressWarnings("unchecked")
  public void configure(Map<String, ?> configs) {
    var values = CONFIG_DEF.parse(configs);
    fields = trimmed((List<String>) values.get(FIELDS_CONFIG));
    if (fields.isEmpty()) {
      throw new ConfigException(FIELDS_CONFIG, "", "최소 한 개의 필드를 지정해야 한다.");
    }
    rubyNested = "ruby".equals(values.get(NESTED_FORMAT_CONFIG));
    timestampFields = trimmed((List<String>) values.get(TIMESTAMP_FIELDS_CONFIG));
  }

  @Override
  @SuppressWarnings("unchecked")
  public R apply(R record) {
    Object value = record.value();
    if (!(value instanceof Map<?, ?>)) {
      // tombstone(null)·Struct 등은 그대로 통과시킨다.
      return record;
    }

    // 원본 Map 을 고치지 않는다. 같은 레코드를 다른 SMT·재시도가 다시 볼 수 있다.
    Map<String, Object> out = new LinkedHashMap<>((Map<String, Object>) value);
    for (String field : fields) {
      Object target = out.get(field);
      if (target instanceof Map<?, ?>) {
        out.put(field, toKeyValueArray((Map<?, ?>) target));
      }
    }
    if (!timestampFields.isEmpty()) {
      String now = ISO_MILLIS.format(Instant.ofEpochMilli(clock.getAsLong()));
      for (String field : timestampFields) {
        out.put(field, now);
      }
    }

    return record.newRecord(
        record.topic(),
        record.kafkaPartition(),
        record.keySchema(),
        record.key(),
        null,
        out,
        record.timestamp(),
        record.headers());
  }

  List<Map<String, Object>> toKeyValueArray(Map<?, ?> obj) {
    List<Map<String, Object>> params = new ArrayList<>(obj.size());
    for (Map.Entry<?, ?> e : obj.entrySet()) {
      Object v = e.getValue();
      if (v == null) {
        continue;
      }
      Map<String, Object> typed = new LinkedHashMap<>(1);
      if (v instanceof Boolean) {
        typed.put(BOOLEAN_VALUE, v);
      } else if (isInteger(v)) {
        typed.put(INT_VALUE, v instanceof BigInteger ? v : ((Number) v).longValue());
      } else if (v instanceof Number) {
        typed.put(FLOAT_VALUE, ((Number) v).doubleValue());
      } else if (v instanceof String) {
        typed.put(STRING_VALUE, v);
      } else {
        typed.put(STRING_VALUE, rubyNested ? RubyInspect.toS(v) : JsonText.write(v));
      }
      Map<String, Object> param = new LinkedHashMap<>(2);
      param.put(KEY, String.valueOf(e.getKey()));
      param.put(VALUE, typed);
      params.add(param);
    }
    return params;
  }

  private static boolean isInteger(Object v) {
    return v instanceof Long || v instanceof Integer || v instanceof Short
        || v instanceof Byte || v instanceof BigInteger
        || (v instanceof BigDecimal && ((BigDecimal) v).scale() <= 0);
  }

  private static List<String> trimmed(List<String> raw) {
    List<String> out = new ArrayList<>();
    for (String s : raw) {
      if (s != null && !s.trim().isEmpty()) {
        out.add(s.trim());
      }
    }
    return out;
  }

  @Override
  public ConfigDef config() {
    return CONFIG_DEF;
  }

  @Override
  public void close() {
  }
}
