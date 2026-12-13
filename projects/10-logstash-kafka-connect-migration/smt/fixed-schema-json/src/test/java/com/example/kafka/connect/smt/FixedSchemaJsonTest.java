package com.example.kafka.connect.smt;

import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.data.Timestamp;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.sink.SinkRecord;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Nested;
import org.junit.jupiter.api.Test;

import java.math.BigDecimal;
import java.math.BigInteger;
import java.time.Instant;
import java.util.Date;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertAll;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * FixedSchemaJson 회귀 테스트.
 *
 * <p>이 SMT 의 존재 이유는 두 가지이고, 테스트도 그 둘을 지킨다.
 * <ol>
 *   <li><b>필드를 잃지 않는다</b> — 입력의 모든 키는 고정 컬럼 <em>또는</em> overflow 중
 *       정확히 한 곳에 나타난다. 특히 타입이 안 맞아 컬럼에 못 넣은 값도 원본이 overflow 에 남아야 한다.</li>
 *   <li><b>스키마가 흔들리지 않는다</b> — Aiven GCS 커넥터가 {@code Schema.equals()} 로 파일을 끊으므로,
 *       레코드 내용과 무관하게 항상 같은 Schema 인스턴스여야 파일이 안 쪼개진다.</li>
 * </ol>
 *
 * <p>내부 구현(JsonWriter 의 private 메서드, TreeMap 정렬 알고리즘)은 테스트하지 않는다.
 * {@code configure()} 와 {@code apply()} 의 공개 계약만 고정한다.</p>
 */
class FixedSchemaJsonTest {

  private static final String FIELDS =
      "timestamp:string,level:string,small_id:int32,user_id:int64,flag:boolean,latency_ms:double";
  private static final String OVERFLOW = "raw_json";

  private static FixedSchemaJson<SinkRecord> transform() {
    return transform(Map.of());
  }

  private static FixedSchemaJson<SinkRecord> transform(Map<String, String> extra) {
    FixedSchemaJson<SinkRecord> smt = new FixedSchemaJson.Value<>();
    Map<String, String> config = new HashMap<>(Map.of(
        FixedSchemaJson.FIELDS_CONFIG, FIELDS,
        FixedSchemaJson.OVERFLOW_FIELD_CONFIG, OVERFLOW));
    config.putAll(extra);
    smt.configure(config);
    return smt;
  }

  private static SinkRecord record(Map<String, Object> value) {
    return new SinkRecord("logs-api", 0, null, null, null, value, 0L);
  }

  private static Struct applyTo(FixedSchemaJson<SinkRecord> smt, Map<String, Object> value) {
    return assertInstanceOf(Struct.class, smt.apply(record(value)).value());
  }

  private static Map<String, Object> map(Object... pairs) {
    Map<String, Object> m = new LinkedHashMap<>();
    for (int i = 0; i < pairs.length; i += 2) {
      m.put((String) pairs[i], pairs[i + 1]);
    }
    return m;
  }

  /**
   * 핵심 불변식: 입력의 모든 non-null 키가 고정 컬럼 <b>또는</b> overflow 중 정확히 한 곳에 있다.
   * 어느 쪽에도 없으면 유실이고, 양쪽에 있으면 중복이다.
   */
  private static void assertNoFieldLoss(Map<String, Object> input, Struct struct) {
    String rawJson = struct.getString(OVERFLOW);
    for (Map.Entry<String, Object> entry : input.entrySet()) {
      String key = String.valueOf(entry.getKey());
      if (entry.getValue() == null) {
        continue;
      }
      boolean inColumn = struct.schema().field(key) != null && struct.get(key) != null;
      // JsonWriter 출력에서 키를 찾는다. 값 비교가 아니라 "존재"만 본다.
      boolean inOverflow = rawJson != null && rawJson.contains("\"" + key + "\":");
      assertTrue(
          inColumn ^ inOverflow,
          String.format(
              "필드 '%s' 는 컬럼 XOR overflow 중 한 곳에만 있어야 한다 (컬럼=%s, overflow=%s, raw_json=%s)",
              key, inColumn, inOverflow, rawJson));
    }
  }

  // ==========================================================================
  // 필수 — 침묵적 데이터 오염 방어
  // ==========================================================================

  @Test
  @DisplayName("정상 레코드: 고정 컬럼은 타입대로, 미선언 필드만 정렬된 JSON 으로")
  void happyPath() {
    FixedSchemaJson<SinkRecord> smt = transform();
    Map<String, Object> input = map(
        "zeta", 3,
        "level", "INFO",
        "@timestamp", "2026-09-01T00:00:00Z",
        "timestamp", "2026-09-01T10:00:00.123Z",
        "user_id", 1001,
        "small_id", 42,
        "flag", true,
        "latency_ms", 12.5,
        "nested", Map.of("b", List.of(2, true), "a", "x"));

    Struct out = applyTo(smt, input);

    assertAll(
        () -> assertEquals("2026-09-01T10:00:00.123Z", out.getString("timestamp")),
        () -> assertEquals("INFO", out.getString("level")),
        () -> assertEquals(42, out.getInt32("small_id")),
        () -> assertEquals(1001L, out.getInt64("user_id")),
        () -> assertEquals(true, out.getBoolean("flag")),
        () -> assertEquals(12.5, out.getFloat64("latency_ms")),
        // 미선언 필드만, 키 사전순으로
        () -> assertEquals(
            "{\"@timestamp\":\"2026-09-01T00:00:00Z\",\"nested\":{\"a\":\"x\",\"b\":[2,true]},\"zeta\":3}",
            out.getString(OVERFLOW)));
    assertNoFieldLoss(input, out);
  }

  @Test
  @DisplayName("미선언 필드가 없으면 overflow 는 null")
  void noOverflowWhenAllDeclared() {
    Struct out = applyTo(transform(), map("timestamp", "t", "user_id", 1L));
    assertNull(out.getString(OVERFLOW));
  }

  @Nested
  @DisplayName("boolean: parseBoolean 이 만들던 조용한 오염 방어")
  class BooleanConversion {

    @Test
    @DisplayName("true/false 문자열만 인정한다 (대소문자·공백 무시)")
    void acceptsOnlyTrueFalse() {
      FixedSchemaJson<SinkRecord> smt = transform();
      assertAll(
          () -> assertEquals(true, applyTo(smt, map("flag", "true")).getBoolean("flag")),
          () -> assertEquals(true, applyTo(smt, map("flag", "TRUE")).getBoolean("flag")),
          () -> assertEquals(true, applyTo(smt, map("flag", " True ")).getBoolean("flag")),
          () -> assertEquals(false, applyTo(smt, map("flag", "false")).getBoolean("flag")),
          () -> assertEquals(false, applyTo(smt, map("flag", "FALSE")).getBoolean("flag")));
    }

    @Test
    @DisplayName("true/false 로 변환되면 overflow 에 남기지 않는다")
    void convertedBooleanIsNotDuplicatedInOverflow() {
      assertNull(applyTo(transform(), map("flag", "true")).getString(OVERFLOW));
    }

    /**
     * 회귀 방어의 핵심. {@code Boolean.parseBoolean("yes")} 는 예외 없이 {@code false} 를 돌려주는데,
     * 그러면 컬럼에 <b>틀린 값</b>이 들어가고 원본은 overflow 로 못 넘어가 조용히 사라진다.
     */
    @Test
    @DisplayName("true/false 가 아닌 문자열은 컬럼에 넣지 않고 원본을 overflow 로 보낸다")
    void nonBooleanStringGoesToOverflow() {
      FixedSchemaJson<SinkRecord> smt = transform();
      for (String bad : List.of("yes", "1", "invalid", "")) {
        Map<String, Object> input = map("flag", bad);
        Struct out = applyTo(smt, input);
        assertAll(
            "flag=" + bad,
            () -> assertNull(out.get("flag"), "잘못된 값이 컬럼에 들어갔다"),
            () -> assertEquals("{\"flag\":\"" + bad + "\"}", out.getString(OVERFLOW)));
        assertNoFieldLoss(input, out);
      }
    }

    @Test
    @DisplayName("coerce=false 면 문자열은 아예 변환하지 않는다")
    void coerceDisabled() {
      FixedSchemaJson<SinkRecord> smt =
          transform(Map.of(FixedSchemaJson.COERCE_CONFIG, "false"));
      Map<String, Object> input = map("flag", "true");
      Struct out = applyTo(smt, input);
      assertAll(
          () -> assertNull(out.get("flag")),
          () -> assertEquals("{\"flag\":\"true\"}", out.getString(OVERFLOW)));
    }
  }

  @Nested
  @DisplayName("정수: 오버플로우·절삭으로 인한 값 왜곡 방어")
  class IntegerConversion {

    @Test
    @DisplayName("int32 범위를 넘으면 잘라내지 않고 overflow 로 보낸다")
    void int32OverflowGoesToOverflow() {
      Map<String, Object> input = map("small_id", 3_000_000_000L);
      Struct out = applyTo(transform(), input);
      assertAll(
          () -> assertNull(out.get("small_id"), "오버플로우 값이 컬럼에 들어갔다"),
          () -> assertEquals("{\"small_id\":3000000000}", out.getString(OVERFLOW)));
      assertNoFieldLoss(input, out);
    }

    @Test
    @DisplayName("int32 경계값은 정상 수용한다")
    void int32Boundaries() {
      FixedSchemaJson<SinkRecord> smt = transform();
      assertAll(
          () -> assertEquals(
              Integer.MAX_VALUE,
              applyTo(smt, map("small_id", (long) Integer.MAX_VALUE)).getInt32("small_id")),
          () -> assertEquals(
              Integer.MIN_VALUE,
              applyTo(smt, map("small_id", (long) Integer.MIN_VALUE)).getInt32("small_id")));
    }

    @Test
    @DisplayName("소수부가 있으면 절삭하지 않고 원본을 overflow 로 보낸다")
    void fractionalIsNotTruncated() {
      Map<String, Object> input = map("user_id", 123.99);
      Struct out = applyTo(transform(), input);
      assertAll(
          () -> assertNull(out.get("user_id"), "123 으로 절삭됐다"),
          () -> assertEquals("{\"user_id\":123.99}", out.getString(OVERFLOW)));
      assertNoFieldLoss(input, out);
    }

    @Test
    @DisplayName("소수부가 없는 실수는 정수로 받는다")
    void integralDoubleIsAccepted() {
      assertEquals(123L, applyTo(transform(), map("user_id", 123.0)).getInt64("user_id"));
    }

    @Test
    @DisplayName("int64 경계값은 정상 수용한다")
    void int64Boundaries() {
      FixedSchemaJson<SinkRecord> smt = transform();
      assertAll(
          () -> assertEquals(
              Long.MAX_VALUE, applyTo(smt, map("user_id", Long.MAX_VALUE)).getInt64("user_id")),
          () -> assertEquals(
              Long.MIN_VALUE, applyTo(smt, map("user_id", Long.MIN_VALUE)).getInt64("user_id")));
    }

    /**
     * BigInteger/BigDecimal 을 double 로 경유하면 2^53 을 넘는 정수가 조용히 바뀐다
     * (9007199254740993 → ...992). 십진 표현 그대로 판정해야 한다.
     */
    @Test
    @DisplayName("BigInteger/BigDecimal 이 정밀도를 잃지 않는다")
    void bigNumbersKeepPrecision() {
      FixedSchemaJson<SinkRecord> smt = transform();
      assertAll(
          () -> assertEquals(
              9007199254740993L,
              applyTo(smt, map("user_id", new BigInteger("9007199254740993"))).getInt64("user_id")),
          () -> assertEquals(
              9007199254740993L,
              applyTo(smt, map("user_id", new BigDecimal("9007199254740993"))).getInt64("user_id")));
    }

    @Test
    @DisplayName("long 범위를 넘는 BigInteger 는 원본을 overflow 로 보낸다")
    void oversizedBigIntegerGoesToOverflow() {
      Map<String, Object> input =
          map("user_id", new BigInteger("123456789012345678901234567890"));
      Struct out = applyTo(transform(), input);
      assertAll(
          () -> assertNull(out.get("user_id")),
          () -> assertNotNull(out.getString(OVERFLOW)));
      assertNoFieldLoss(input, out);
    }

    @Test
    @DisplayName("문자열 숫자는 coerce 로 받고, 파싱 실패는 overflow 로 보낸다")
    void stringCoercion() {
      FixedSchemaJson<SinkRecord> smt = transform();
      assertEquals(123L, applyTo(smt, map("user_id", "123")).getInt64("user_id"));

      Map<String, Object> bad = map("user_id", "NOT_A_NUMBER");
      Struct out = applyTo(smt, bad);
      assertAll(
          () -> assertNull(out.get("user_id")),
          () -> assertEquals("{\"user_id\":\"NOT_A_NUMBER\"}", out.getString(OVERFLOW)));
      assertNoFieldLoss(bad, out);
    }
  }

  @Test
  @DisplayName("null 키가 섞여도 NPE 없이 통과한다")
  void nullKeyIsNormalized() {
    Map<String, Object> input = new LinkedHashMap<>();
    input.put(null, "foo");
    input.put("timestamp", "t");

    Struct out = applyTo(transform(), input);
    assertAll(
        () -> assertEquals("t", out.getString("timestamp")),
        () -> assertEquals("{\"null\":\"foo\"}", out.getString(OVERFLOW)));
  }

  @Test
  @DisplayName("$Key 는 지원하지 않으므로 즉시 실패한다")
  void keyVariantFailsFast() {
    FixedSchemaJson<SinkRecord> key = new FixedSchemaJson.Key<>();
    key.configure(Map.of(
        FixedSchemaJson.FIELDS_CONFIG, FIELDS,
        FixedSchemaJson.OVERFLOW_FIELD_CONFIG, OVERFLOW));
    assertThrows(
        UnsupportedOperationException.class, () -> key.apply(record(map("timestamp", "t"))));
  }

  // ==========================================================================
  // 필수 — 스키마 안정성 (파일 분할 방어)
  // ==========================================================================

  /**
   * Aiven GCS 커넥터는 {@code Schema.equals()} 로 파일을 끊는다. 레코드 모양이 달라도
   * 같은 Schema <b>인스턴스</b>여야 파일이 안 쪼개진다. equals 가 아니라 identity 를 본다.
   */
  @Test
  @DisplayName("레코드 모양이 달라도 Schema 인스턴스가 동일하다")
  void schemaInstanceIsStableAcrossRecords() {
    FixedSchemaJson<SinkRecord> smt = transform();

    Schema first = smt.apply(record(map(
        "timestamp", "t", "level", "INFO", "small_id", 1,
        "user_id", 2L, "flag", true, "latency_ms", 1.0))).valueSchema();
    Schema onlyOne = smt.apply(record(map("timestamp", "t"))).valueSchema();
    Schema onlyUnknown = smt.apply(record(map(
        "a", 1, "b", 2, "c", 3, "d", 4, "e", 5,
        "f", 6, "g", 7, "h", 8, "i", 9, "j", 10))).valueSchema();
    Schema allBroken = smt.apply(record(map(
        "small_id", "nope", "user_id", "nope", "flag", "nope"))).valueSchema();
    Schema empty = smt.apply(record(map())).valueSchema();

    assertAll(
        () -> assertSame(first, onlyOne),
        () -> assertSame(first, onlyUnknown),
        () -> assertSame(first, allBroken),
        () -> assertSame(first, empty));
  }

  @Test
  @DisplayName("Schema 필드 순서가 선언 순서와 같고 overflow 가 마지막이다")
  void schemaFieldOrderFollowsDeclaration() {
    Schema schema = transform().apply(record(map("timestamp", "t"))).valueSchema();
    assertEquals(
        List.of("timestamp", "level", "small_id", "user_id", "flag", "latency_ms", OVERFLOW),
        schema.fields().stream().map(org.apache.kafka.connect.data.Field::name).toList());
  }

  // ==========================================================================
  // 권장 — 재처리 결정론성
  // ==========================================================================

  /**
   * 재처리 시 같은 입력이 같은 바이트를 만들어야 파일명이 같아지고 덮어쓰기가 성립한다.
   * TreeMap 정렬 알고리즘이 아니라 "삽입 순서를 뒤섞어도 결과가 같다"를 블랙박스로 본다.
   */
  @Test
  @DisplayName("입력 키 순서가 달라도 overflow 문자열이 동일하다")
  void overflowIsDeterministicRegardlessOfInputOrder() {
    FixedSchemaJson<SinkRecord> smt = transform();
    String a = applyTo(smt, map("zeta", 1, "alpha", 2, "mid", 3)).getString(OVERFLOW);
    String b = applyTo(smt, map("mid", 3, "zeta", 1, "alpha", 2)).getString(OVERFLOW);
    String c = applyTo(smt, map("alpha", 2, "mid", 3, "zeta", 1)).getString(OVERFLOW);
    assertAll(
        () -> assertEquals(a, b),
        () -> assertEquals(a, c),
        () -> assertEquals("{\"alpha\":2,\"mid\":3,\"zeta\":1}", a));
  }

  // ==========================================================================
  // 권장 — 통과 정책
  // ==========================================================================

  @Test
  @DisplayName("Map 이 아닌 value 는 손대지 않고 통과시킨다")
  void nonMapValuePassesThrough() {
    SinkRecord in = new SinkRecord("logs-api", 0, null, null, null, "plain string", 0L);
    SinkRecord out = transform().apply(in);
    assertAll(
        () -> assertSame(in, out),
        () -> assertEquals("plain string", out.value()));
  }

  @Test
  @DisplayName("tombstone(value=null) 은 그대로 통과시킨다")
  void tombstonePassesThrough() {
    SinkRecord in = new SinkRecord("logs-api", 0, null, null, null, null, 0L);
    assertSame(in, transform().apply(in));
  }

  @Test
  @DisplayName("overflow.field 를 비우면 미선언 필드를 버린다")
  void emptyOverflowFieldDropsUnknown() {
    FixedSchemaJson<SinkRecord> smt =
        transform(Map.of(FixedSchemaJson.OVERFLOW_FIELD_CONFIG, ""));
    Struct out = applyTo(smt, map("timestamp", "t", "dropped", "gone"));
    assertAll(
        () -> assertEquals("t", out.getString("timestamp")),
        () -> assertNull(out.schema().field(OVERFLOW), "overflow 컬럼이 생기면 안 된다"));
  }

  // ==========================================================================
  // 권장 — 설정 검증
  // ==========================================================================

  @Test
  @DisplayName("잘못된 설정은 configure 단계에서 실패한다")
  void invalidConfigFailsAtConfigureTime() {
    assertAll(
        () -> assertThrows(
            Exception.class,
            () -> new FixedSchemaJson.Value<SinkRecord>().configure(
                Map.of(FixedSchemaJson.FIELDS_CONFIG, "")),
            "빈 fields"),
        () -> assertThrows(
            Exception.class,
            () -> new FixedSchemaJson.Value<SinkRecord>().configure(
                Map.of(FixedSchemaJson.FIELDS_CONFIG, "user_id")),
            "타입 없는 선언"),
        () -> assertThrows(
            Exception.class,
            () -> new FixedSchemaJson.Value<SinkRecord>().configure(
                Map.of(FixedSchemaJson.FIELDS_CONFIG, "user_id:uuid")),
            "지원하지 않는 타입"),
        () -> assertThrows(
            Exception.class,
            () -> new FixedSchemaJson.Value<SinkRecord>().configure(Map.of(
                FixedSchemaJson.FIELDS_CONFIG, "user_id:int64,raw_json:string",
                FixedSchemaJson.OVERFLOW_FIELD_CONFIG, "raw_json")),
            "overflow.field 가 fields 와 충돌"));
  }

  // ==========================================================================
  // struct / timestamp / on.mismatch — BigQuery RECORD·TIMESTAMP 컬럼과 Logstash skip_invalid_rows 재현
  // ==========================================================================

  private static final String NESTED_FIELDS =
      "server_time:timestamp,ad_id:int64,name:string,"
          + "params:struct<click_key:string,o_id:int64,at:timestamp,inner:struct<Flag:boolean>>";

  private static FixedSchemaJson<SinkRecord> nested(String overflow, String onMismatch) {
    FixedSchemaJson<SinkRecord> smt = new FixedSchemaJson.Value<>();
    smt.configure(Map.of(
        FixedSchemaJson.FIELDS_CONFIG, NESTED_FIELDS,
        FixedSchemaJson.OVERFLOW_FIELD_CONFIG, overflow,
        FixedSchemaJson.ON_MISMATCH_CONFIG, onMismatch));
    return smt;
  }

  private static Date date(String iso) {
    return Date.from(Instant.parse(iso));
  }

  @Nested
  @DisplayName("struct 타입")
  class StructType {

    @Test
    @DisplayName("중첩 객체가 Struct 가 되고 선언 순서와 하위 타입을 따른다")
    void nestedMapBecomesStruct() {
      Struct out = applyTo(nested("", "null"), map(
          "ad_id", 7,
          "params", map("o_id", "42", "click_key", "ck", "inner", map("Flag", true))));

      Schema params = out.schema().field("params").schema();
      assertAll(
          () -> assertEquals(Schema.Type.STRUCT, params.type()),
          () -> assertTrue(params.isOptional()),
          () -> assertEquals(
              List.of("click_key", "o_id", "at", "inner"),
              params.fields().stream().map(f -> f.name()).toList()),
          () -> assertEquals("ck", out.getStruct("params").getString("click_key")),
          () -> assertEquals(42L, out.getStruct("params").getInt64("o_id")),
          () -> assertEquals(true, out.getStruct("params").getStruct("inner").getBoolean("Flag")));
    }

    @Test
    @DisplayName("객체가 없거나 null 이면 Struct 컬럼은 null 이다")
    void missingOrNullStructIsNull() {
      Map<String, Object> withNull = map("ad_id", 1);
      withNull.put("params", null);
      assertAll(
          () -> assertNull(applyTo(nested("", "null"), map("ad_id", 1)).get("params")),
          () -> assertNull(applyTo(nested("", "fail"), withNull).get("params")));
    }

    @Test
    @DisplayName("선언하지 않은 하위 필드는 overflow 로 가고, overflow 가 비면 버린다")
    void undeclaredSubFieldsGoToOverflow() {
      Map<String, Object> value = map(
          "params", map("click_key", "ck", "extra", "x", "inner", map("Flag", false, "more", 1)));

      Struct kept = applyTo(nested(OVERFLOW, "null"), value);
      Struct dropped = applyTo(nested("", "fail"), value);
      assertAll(
          () -> assertEquals(
              "{\"params\":{\"extra\":\"x\",\"inner\":{\"more\":1}}}", kept.getString(OVERFLOW)),
          () -> assertEquals("ck", kept.getStruct("params").getString("click_key")),
          () -> assertNull(dropped.schema().field(OVERFLOW)),
          () -> assertEquals(false, dropped.getStruct("params").getStruct("inner").getBoolean("Flag")));
    }

    @Test
    @DisplayName("null 모드: 하위 값 변환 실패는 그 하위 필드만 null, 원본은 overflow 에 남는다")
    void subFieldMismatchKeepsRawInOverflow() {
      Struct out = applyTo(nested(OVERFLOW, "null"), map("params", map("o_id", "abc", "click_key", "ck")));
      assertAll(
          () -> assertNull(out.getStruct("params").get("o_id")),
          () -> assertEquals("ck", out.getStruct("params").getString("click_key")),
          () -> assertEquals("{\"params\":{\"o_id\":\"abc\"}}", out.getString(OVERFLOW)));
    }

    @Test
    @DisplayName("null 모드: 객체 자리에 다른 값이 오면 컬럼은 null, 원본은 overflow")
    void nonMapForStructIsNull() {
      Struct out = applyTo(nested(OVERFLOW, "null"), map("params", "not-an-object"));
      assertAll(
          () -> assertNull(out.get("params")),
          () -> assertEquals("{\"params\":\"not-an-object\"}", out.getString(OVERFLOW)));
    }

    @Test
    @DisplayName("레코드가 달라도 struct 의 Schema 인스턴스는 같다")
    void structSchemaIsStable() {
      FixedSchemaJson<SinkRecord> smt = nested("", "null");
      Struct a = applyTo(smt, map("params", map("click_key", "a")));
      Struct b = applyTo(smt, map("params", map("o_id", 1, "zzz", 2)));
      assertAll(
          () -> assertSame(a.schema(), b.schema()),
          () -> assertSame(a.getStruct("params").schema(), b.getStruct("params").schema()));
    }
  }

  @Nested
  @DisplayName("timestamp 타입")
  class TimestampType {

    @Test
    @DisplayName("스키마는 Connect Timestamp 논리 타입이다")
    void schemaIsLogicalTimestamp() {
      Schema schema = applyTo(nested("", "null"), map("ad_id", 1)).schema().field("server_time").schema();
      assertAll(
          () -> assertEquals(Timestamp.LOGICAL_NAME, schema.name()),
          () -> assertEquals(Schema.Type.INT64, schema.type()),
          () -> assertTrue(schema.isOptional()));
    }

    @Test
    @DisplayName("offset·Z·공백 구분·offset 없음(UTC)·' UTC' 접미사를 같은 시각으로 읽는다")
    void acceptsIsoVariants() {
      Date expected = date("2026-11-25T01:02:03.123Z");
      FixedSchemaJson<SinkRecord> smt = nested("", "fail");
      for (String text : List.of(
          "2026-11-25T10:02:03.123+09:00",
          "2026-11-25T01:02:03.123Z",
          "2026-11-25T01:02:03.123+00:00",
          "2026-11-25 01:02:03.123+00:00",
          "2026-11-25T01:02:03.123",
          "2026-11-25 01:02:03.123000 UTC",
          "  2026-11-25T01:02:03.123Z  ")) {
        assertEquals(expected, applyTo(smt, map("server_time", text)).get("server_time"), text);
      }
    }

    @Test
    @DisplayName("소수부가 없어도 되고, 밀리초 아래 자릿수는 버린다")
    void fractionHandling() {
      FixedSchemaJson<SinkRecord> smt = nested("", "fail");
      assertAll(
          () -> assertEquals(
              date("2026-11-25T01:02:03Z"),
              applyTo(smt, map("server_time", "2026-11-25T01:02:03Z")).get("server_time")),
          () -> assertEquals(
              date("2026-11-25T01:02:03.123Z"),
              applyTo(smt, map("server_time", "2026-11-25T01:02:03.123999Z")).get("server_time")));
    }

    @Test
    @DisplayName("java.util.Date 는 그대로 통과한다")
    void dateInstancePassesThrough() {
      Date now = date("2026-11-25T01:02:03.004Z");
      assertEquals(now, applyTo(nested("", "fail"), map("server_time", now)).get("server_time"));
    }

    @Test
    @DisplayName("struct 안의 timestamp 도 바꾼다")
    void timestampInsideStruct() {
      Struct out = applyTo(nested("", "fail"), map("params", map("at", "2026-11-25T10:00:00+09:00")));
      assertEquals(date("2026-11-25T01:00:00Z"), out.getStruct("params").get("at"));
    }

    @Test
    @DisplayName("null 모드: 읽지 못한 시각은 null, 원본은 overflow (숫자 epoch 는 받지 않는다)")
    void unparsableIsNullInNullMode() {
      FixedSchemaJson<SinkRecord> smt = nested(OVERFLOW, "null");
      Struct text = applyTo(smt, map("server_time", "yesterday"));
      Struct number = applyTo(smt, map("server_time", 1795564800L));
      assertAll(
          () -> assertNull(text.get("server_time")),
          () -> assertEquals("{\"server_time\":\"yesterday\"}", text.getString(OVERFLOW)),
          () -> assertNull(number.get("server_time")),
          () -> assertEquals("{\"server_time\":1795564800}", number.getString(OVERFLOW)));
    }
  }

  @Nested
  @DisplayName("on.mismatch=fail")
  class FailOnMismatch {

    private void assertFails(Map<String, Object> value, String path) {
      DataException e = assertThrows(DataException.class, () -> nested("", "fail").apply(record(value)));
      assertTrue(e.getMessage().contains("'" + path + "'"), e.getMessage());
    }

    @Test
    @DisplayName("타입이 맞지 않으면 DataException 을 던지고 메시지에 필드 경로가 있다")
    void throwsWithFieldPath() {
      assertAll(
          () -> assertFails(map("ad_id", "abc"), "ad_id"),
          () -> assertFails(map("ad_id", 1.5), "ad_id"),
          () -> assertFails(map("server_time", "yesterday"), "server_time"),
          () -> assertFails(map("server_time", 1795564800L), "server_time"),
          () -> assertFails(map("params", "not-an-object"), "params"),
          () -> assertFails(map("params", List.of(1)), "params"),
          () -> assertFails(map("params", map("o_id", "abc")), "params.o_id"),
          () -> assertFails(map("params", map("inner", map("Flag", "maybe"))), "params.inner.Flag"));
    }

    @Test
    @DisplayName("오류 메시지에 값은 넣지 않는다")
    void messageOmitsValue() {
      DataException e = assertThrows(
          DataException.class, () -> nested("", "fail").apply(record(map("ad_id", "secret-value"))));
      assertTrue(!e.getMessage().contains("secret-value"), e.getMessage());
    }

    @Test
    @DisplayName("문자열 컬럼에 객체·배열이 오면 실패한다 (null 모드는 JSON 문자열로 넣는다)")
    void containerIntoStringFails() {
      assertAll(
          () -> assertFails(map("name", map("a", 1)), "name"),
          () -> assertFails(map("name", List.of("a")), "name"),
          () -> assertEquals(
              "{\"a\":1}", applyTo(nested("", "null"), map("name", map("a", 1))).getString("name")));
    }

    @Test
    @DisplayName("BigQuery 가 받아 주는 값은 실패가 아니다: 숫자 문자열, 정수인 실수, 문자열 컬럼의 숫자")
    void coercibleValuesPass() {
      Struct out = applyTo(nested("", "fail"), map(
          "ad_id", "123", "name", 45, "params", map("o_id", 7.0, "inner", map("Flag", "TRUE"))));
      assertAll(
          () -> assertEquals(123L, out.getInt64("ad_id")),
          () -> assertEquals("45", out.getString("name")),
          () -> assertEquals(7L, out.getStruct("params").getInt64("o_id")),
          () -> assertEquals(true, out.getStruct("params").getStruct("inner").getBoolean("Flag")));
    }

    @Test
    @DisplayName("null 값과 선언하지 않은 필드는 실패가 아니다")
    void nullAndUnknownAreNotMismatch() {
      Map<String, Object> value = map("unknown", map("x", 1), "params", map("extra", List.of(1)));
      value.put("ad_id", null);
      Struct out = applyTo(nested("", "fail"), value);
      assertAll(
          () -> assertNull(out.get("ad_id")),
          () -> assertNotNull(out.getStruct("params")));
    }
  }

  @Test
  @DisplayName("struct·on.mismatch 의 잘못된 설정은 configure 단계에서 실패한다")
  void invalidNestedConfigFailsAtConfigureTime() {
    for (String fields : List.of(
        "p:struct<a:string",
        "p:struct<a:string>>",
        "p:struct<>",
        "p:struct<a>",
        "p:struct<a:uuid>")) {
      assertThrows(
          Exception.class,
          () -> new FixedSchemaJson.Value<SinkRecord>().configure(Map.of(FixedSchemaJson.FIELDS_CONFIG, fields)),
          fields);
    }
    assertThrows(
        Exception.class,
        () -> new FixedSchemaJson.Value<SinkRecord>().configure(Map.of(
            FixedSchemaJson.FIELDS_CONFIG, "a:string",
            FixedSchemaJson.ON_MISMATCH_CONFIG, "drop")),
        "알 수 없는 on.mismatch");
  }

  @Test
  @DisplayName("타입 키워드는 대소문자를 가리지 않고, struct 하위 필드 이름은 대소문자를 유지한다")
  void typeKeywordCaseInsensitive() {
    FixedSchemaJson<SinkRecord> smt = new FixedSchemaJson.Value<>();
    smt.configure(Map.of(
        FixedSchemaJson.FIELDS_CONFIG, "t:TIMESTAMP, p:STRUCT<CamelKey:String>",
        FixedSchemaJson.OVERFLOW_FIELD_CONFIG, ""));
    Struct out = applyTo(smt, map("t", "2026-11-25T00:00:00Z", "p", map("CamelKey", "v")));
    assertAll(
        () -> assertEquals(date("2026-11-25T00:00:00Z"), out.get("t")),
        () -> assertEquals("v", out.getStruct("p").getString("CamelKey")));
  }
}
