package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.json.JsonConverter;
import org.apache.kafka.connect.sink.SinkRecord;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.math.BigDecimal;
import java.math.BigInteger;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.stream.Stream;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotSame;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * 기대값은 공식 이미지 logstash:8.9.1 에 service-a applog 의 두 단계 필터
 * ({@code if ![app] or ![app][sdk_version_code] → add_field 1}, {@code convert integer})를 그대로 넣고
 * 같은 입력을 돌린 출력이다(2026-11-12). 표는 {@code logstash-8.9.1-sdk-version-code.jsonl}.
 */
class FieldDefaultTest {

  /** 2026-11-12T10:00:00.123Z */
  private static final long KAFKA_TS = 1794477600123L;

  private static final JsonConverter JSON = new JsonConverter();

  static {
    JSON.configure(Map.of("schemas.enable", "false"), false);
  }

  private static FieldDefault<SinkRecord> smt(String... kv) {
    Map<String, String> cfg = new HashMap<>();
    cfg.put("field", "app.sdk_version_code");
    cfg.put("default", "1");
    for (int i = 0; i < kv.length; i += 2) {
      cfg.put(kv[i], kv[i + 1]);
    }
    FieldDefault<SinkRecord> t = new FieldDefault.Value<>();
    t.configure(cfg);
    return t;
  }

  private static SinkRecord record(Object value) {
    return new SinkRecord("service-a", 0, null, null, null, value, 42L, KAFKA_TS, TimestampType.CREATE_TIME);
  }

  /** 워커의 JsonConverter(schemas.enable=false)가 만드는 값과 같은 Map. */
  @SuppressWarnings("unchecked")
  private static Map<String, Object> json(String s) {
    return (Map<String, Object>) JSON.toConnectData("service-a", s.getBytes(StandardCharsets.UTF_8)).value();
  }

  private static Object jsonValue(String s) {
    return json("{\"v\":" + s + "}").get("v");
  }

  @SuppressWarnings("unchecked")
  private static Map<String, Object> apply(Map<String, Object> in) {
    return (Map<String, Object>) smt().apply(record(in)).value();
  }

  @SuppressWarnings("unchecked")
  private static Object app(Map<String, Object> m) {
    return m.get("app");
  }

  // ── Logstash 8.9.1 대조표 ──────────────────────────────────────────────────

  /** long 범위를 넘는 입력은 JsonConverter 가 long 으로 읽지 못하고 이 SMT 도 일부러 다르게 둔다(아래 별도 테스트). */
  private static final Set<String> NOT_IN_LONG_RANGE = Set.of("33_big", "34_bignum", "44_float_big");

  static Stream<String> logstashRows() throws Exception {
    try (var in = FieldDefaultTest.class.getResourceAsStream("/logstash-8.9.1-sdk-version-code.jsonl");
         var r = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8))) {
      List<String> rows = r.lines().filter(l -> !l.isBlank()).toList();
      assertEquals(50, rows.size());
      return rows.stream();
    }
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("logstashRows")
  @SuppressWarnings("unchecked")
  void Logstash_8_9_1_과_같다(String row) {
    Map<String, Object> r = json(row);
    Map<String, Object> input = (Map<String, Object>) r.get("in");
    Map<String, Object> expected = (Map<String, Object>) r.get("out");
    String id = (String) input.get("id");
    if (NOT_IN_LONG_RANGE.contains(id)) {
      return;
    }
    Map<String, Object> out = apply(input);
    assertEquals(expected.containsKey("app"), out.containsKey("app"), id);
    assertEquals(expected.get("app"), out.get("app"), id);
    assertEquals(expected.get("tags"), out.get("tags"), id);
  }

  // ── 브리프 최소 사례 (대조표에도 있지만 읽기 쉽게 따로 둔다) ────────────────

  @Test
  void app_이_없으면_만든다() {
    var out = apply(json("{\"id\":\"x\"}"));
    assertEquals(Map.of("sdk_version_code", 1L), app(out));
    assertEquals("x", out.get("id"));
  }

  @Test
  void app_에_필드가_없으면_추가하고_다른_키는_보존한다() {
    // JsonConverter 는 HashMap 을 주므로 키 순서 확인은 LinkedHashMap 으로 직접 만든다.
    Map<String, Object> appIn = new LinkedHashMap<>();
    appIn.put("name", "service-a");
    appIn.put("v", 7L);
    Map<String, Object> in = new LinkedHashMap<>();
    in.put("app", appIn);
    var out = apply(in);
    assertEquals(List.of("name", "v", "sdk_version_code"), List.copyOf(((Map<?, ?>) app(out)).keySet()));
    assertEquals(Map.of("name", "service-a", "v", 7L, "sdk_version_code", 1L), app(out));
  }

  @Test
  void 정수는_그대로() {
    assertEquals(Map.of("sdk_version_code", 4L), app(apply(json("{\"app\":{\"sdk_version_code\":4}}"))));
  }

  @Test
  void 문자열_숫자는_정수로() {
    assertEquals(Map.of("sdk_version_code", 4L), app(apply(json("{\"app\":{\"sdk_version_code\":\"4\"}}"))));
  }

  @Test
  void 그_밖의_값은_Logstash_규칙대로() {
    assertEquals(4L, FieldDefault.toInteger("4.7"));
    assertEquals(0L, FieldDefault.toInteger("abc"));
    assertEquals(12L, FieldDefault.toInteger("12abc"));
    assertEquals(4L, FieldDefault.toInteger(4.7));
    assertEquals(-4L, FieldDefault.toInteger(-4.7));
    assertEquals(4L, FieldDefault.toInteger(new BigDecimal("4.7")));
    assertEquals(1L, FieldDefault.toInteger(true));
    assertEquals(0L, FieldDefault.toInteger(false));
    // null 은 기본값과 함께 배열이 된다: Array(nil) << "1" → ["1"] → [1]
    assertEquals(Map.of("sdk_version_code", List.of(1L)),
        app(apply(json("{\"app\":{\"sdk_version_code\":null}}"))));
    // false·빈 문자열도 거짓이라 [기존값, "1"] → [0, 1]
    assertEquals(Map.of("sdk_version_code", List.of(0L, 1L)),
        app(apply(json("{\"app\":{\"sdk_version_code\":false}}"))));
    assertEquals(Map.of("sdk_version_code", List.of(0L, 1L)),
        app(apply(json("{\"app\":{\"sdk_version_code\":\"\"}}"))));
    // 0 은 참이라 기본값을 넣지 않는다
    assertEquals(Map.of("sdk_version_code", 0L), app(apply(json("{\"app\":{\"sdk_version_code\":0}}"))));
  }

  @Test
  void Ruby_String_to_i_경계() {
    // logstash:8.9.1 번들 JRuby 에서 "...".tr(",", "").to_i 로 얻은 값
    Object[][] cases = {
        {"0d", 0}, {"0_1", 1}, {" -0d5", -5}, {"0D7", 7}, {"00d5", 0}, {"1_2_3", 123}, {"\u000B5", 5},
        {" 5", 0}, {"0d_5", 0}, {"-0", 0}, {"0x", 0}, {"+", 0}, {"--1", 0}, {"0b1", 0}, {"0o7", 0},
        {"1,2,3", 123}, {"\u00005", 0}, {"5\u00006", 5}, {"-_1", 0}, {"0_d5", 0},
        {"1__0", 1}, {"12_", 12}, {"_12", 0}, {"- 3", 0}, {"+-3", 0}, {"４", 0}, {"\t\n7", 7}, {"007", 7},
    };
    for (Object[] c : cases) {
      assertEquals(((Integer) c[1]).longValue(), FieldDefault.toInteger(c[0]), Arrays.toString(c));
    }
  }

  @Test
  void long_범위를_넘으면_원값을_둔다() {
    // Logstash 는 Bignum(99999999999999999999)을 쓰지만 ES long 매핑이 거부한다 — 이 SMT 만 다른 지점.
    assertEquals("99999999999999999999", FieldDefault.toInteger("99999999999999999999"));
    BigInteger big = new BigInteger("99999999999999999999");
    assertSame(big, FieldDefault.toInteger(big));
    assertEquals(1.0e20, FieldDefault.toInteger(1.0e20));
    assertEquals(Long.MAX_VALUE, FieldDefault.toInteger("9223372036854775807"));
    assertEquals(Long.MIN_VALUE, FieldDefault.toInteger("-9223372036854775808"));
  }

  @Test
  void NaN_과_무한대는_변환_실패_태그() {
    Map<String, Object> app = new LinkedHashMap<>();
    app.put("sdk_version_code", Double.NaN);
    Map<String, Object> in = new LinkedHashMap<>();
    in.put("app", app);
    var out = apply(in);
    assertTrue(Double.isNaN((Double) ((Map<?, ?>) app(out)).get("sdk_version_code")));
    assertEquals(List.of("_mutate_error"), out.get("tags"));
  }

  // ── 경로 중간이 객체가 아님 ───────────────────────────────────────────────

  @Test
  void 경로_중간이_스칼라면_그대로_두고_mutate_error_태그() {
    var out = apply(json("{\"app\":\"foo\",\"tags\":[\"a\"]}"));
    assertEquals("foo", out.get("app"));
    assertEquals(List.of("a", "_mutate_error"), out.get("tags"));
    // 이미 있는 태그는 중복해서 붙이지 않는다(Logstash Event.tag)
    var again = (Map<?, ?>) smt().apply(record(out)).value();
    assertEquals(List.of("a", "_mutate_error"), again.get("tags"));
  }

  @Test
  void 경로_중간이_배열이면_아무것도_하지_않는다() {
    var in = record(json("{\"app\":[1,2]}"));
    assertSame(in, smt().apply(in));
  }

  @Test
  void 세_단계_경로도_중간_객체를_만든다() {
    var t = smt("field", "a.b.c", "default", "7");
    var out = (Map<?, ?>) t.apply(record(json("{\"a\":{\"x\":1}}"))).value();
    assertEquals(Map.of("x", 1L, "b", Map.of("c", 7L)), out.get("a"));
  }

  // ── 값 타입·불변·멱등 ─────────────────────────────────────────────────────

  @Test
  void tombstone_은_그대로() {
    var r = record(null);
    assertSame(r, smt().apply(r));
  }

  @Test
  void Map_이_아닌_값은_그대로() {
    var r = record("plain text");
    assertSame(r, smt().apply(r));
  }

  @Test
  void Struct_는_지원하지_않는다() {
    Schema s = SchemaBuilder.struct().field("id", Schema.STRING_SCHEMA).build();
    var r = new SinkRecord("service-a", 0, null, null, s, new Struct(s).put("id", "x"), 0L, KAFKA_TS,
        TimestampType.CREATE_TIME);
    assertThrows(DataException.class, () -> smt().apply(r));
  }

  @Test
  void 원본_Map_을_바꾸지_않는다() {
    Map<String, Object> app = new LinkedHashMap<>();
    app.put("sdk_version_code", "4");
    app.put("n", 1L);
    Map<String, Object> in = new LinkedHashMap<>();
    in.put("app", app);
    in.put("m", 2L);
    var out = apply(in);
    assertEquals("4", app.get("sdk_version_code"));
    assertEquals(Map.of("sdk_version_code", "4", "n", 1L), in.get("app"));
    assertNotSame(app, out.get("app"));
    assertEquals(List.of("app", "m"), List.copyOf(out.keySet()));
  }

  @Test
  void 다시_적용해도_같다() {
    for (String s : List.of("{}", "{\"app\":{\"sdk_version_code\":\"4\"}}", "{\"app\":{\"sdk_version_code\":null}}",
        "{\"app\":\"foo\"}", "{\"app\":{\"sdk_version_code\":[\"3\",true]}}")) {
      var once = apply(json(s));
      assertEquals(once, apply(once), s);
    }
  }

  // ── 설정 ──────────────────────────────────────────────────────────────────

  @Test
  void 잘못된_설정은_거부() {
    assertThrows(ConfigException.class, () -> smt("field", " "));
    assertThrows(ConfigException.class, () -> smt("field", "app..v"));
    assertThrows(ConfigException.class, () -> smt("field", ".v"));
    assertThrows(ConfigException.class, () -> smt("default", ""));
    assertThrows(ConfigException.class, () -> smt("convert", "float"));
    var noField = new FieldDefault.Value<SinkRecord>();
    assertThrows(ConfigException.class, () -> noField.configure(Map.of("default", "1")));
    var noDefault = new FieldDefault.Value<SinkRecord>();
    assertThrows(ConfigException.class, () -> noDefault.configure(Map.of("field", "a")));
  }

  @Test
  void 값_변환은_jsonValue_와_일관() {
    // JsonConverter 는 정수를 Long, 실수를 Double 로 준다 — toInteger 가 둘 다 받는다.
    assertEquals(4L, FieldDefault.toInteger(jsonValue("4")));
    assertEquals(4L, FieldDefault.toInteger(jsonValue("4.7")));
    assertFalse(FieldDefault.toInteger(jsonValue("4")) instanceof Integer);
  }

  // ── 체인: LogstashTimestamp(logstash8, copy.to) → FieldDefault → DateShardedTopic(UTC) ─────────

  @Test
  void service_a_체인() {
    var ts = new LogstashTimestamp.Value<SinkRecord>();
    ts.configure(Map.of("precision", "logstash8", "copy.to", "consumer_timestamp"));
    var sdk = smt();
    var shard = new DateShardedTopic<SinkRecord>();
    shard.configure(Map.of("date.field", "@timestamp", "timezone", "UTC", "separator", "-",
        "table.prefix", "test_css_applog"));

    // app 없음, @timestamp 는 KST 오프셋(UTC 로 전날) + 나노초
    var r1 = shard.apply(sdk.apply(ts.apply(record(json(
        "{\"@timestamp\":\"2026-11-12T08:59:59.123456789+09:00\",\"event\":\"view\"}")))));
    var v1 = (Map<?, ?>) r1.value();
    assertEquals("test_css_applog-20261111", r1.topic());
    assertEquals("2026-11-11T23:59:59.123456789Z", v1.get("@timestamp"));
    assertEquals("2026-11-11T23:59:59.123456789Z", v1.get("consumer_timestamp"));
    assertEquals(Map.of("sdk_version_code", 1L), v1.get("app"));

    // 문자열 "4", @timestamp 없음 → 레코드 시각
    var r2 = shard.apply(sdk.apply(ts.apply(record(json("{\"app\":{\"sdk_version_code\":\"4\",\"name\":\"x\"}}")))));
    var v2 = (Map<?, ?>) r2.value();
    assertEquals("test_css_applog-20261112", r2.topic());
    assertEquals("2026-11-12T10:00:00.123Z", v2.get("@timestamp"));
    assertEquals("2026-11-12T10:00:00.123Z", v2.get("consumer_timestamp"));
    assertEquals(Map.of("sdk_version_code", 4L, "name", "x"), v2.get("app"));

    // FieldDefault 를 LogstashTimestamp 앞에 둬도 결과가 같다(서로 다른 필드만 건드린다)
    var swapped = shard.apply(ts.apply(sdk.apply(record(json(
        "{\"@timestamp\":\"2026-11-12T08:59:59.123456789+09:00\",\"event\":\"view\"}")))));
    assertEquals(r1.topic(), swapped.topic());
    assertEquals(v1, swapped.value());
  }
}
