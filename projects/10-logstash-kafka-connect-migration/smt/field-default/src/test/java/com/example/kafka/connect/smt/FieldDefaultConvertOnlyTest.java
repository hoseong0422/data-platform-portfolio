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
import java.util.stream.Stream;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * {@code default} 를 뺀 모드 — Logstash {@code if [f] { mutate { convert => ... } }}.
 *
 * <p>기대값은 공식 이미지 logstash:7.10.2(운영 logstash-host-03 과 같은 버전, mutate 3.5.0)에 아래 filter 를 넣고
 * 같은 입력을 돌린 출력이다(2026-11-19). 파이프라인은 같은 이름의 {@code .conf} 리소스.
 * <ul>
 *   <li>{@code logstash-7.10.2-admin-api-boolean.jsonl} — 운영 {@code svcadm_prd_admin_api.conf} filter 원문
 *       ({@code [trace][additional_infos][hash][enable]}, {@code [trace][params][enable]} 를 boolean 으로). 153건</li>
 *   <li>{@code logstash-7.10.2-guarded-integer.jsonl} — {@code if [a][b] { convert integer }}. 74건</li>
 * </ul>
 */
class FieldDefaultConvertOnlyTest {

  /** 2026-11-17T04:30:58.445Z */
  private static final long KAFKA_TS = 1794889858445L;

  private static final JsonConverter JSON = new JsonConverter();

  static {
    JSON.configure(Map.of("schemas.enable", "false"), false);
  }

  private static FieldDefault<SinkRecord> smt(String field, String convert) {
    Map<String, String> cfg = new HashMap<>();
    cfg.put("field", field);
    cfg.put("convert", convert);
    FieldDefault<SinkRecord> t = new FieldDefault.Value<>();
    t.configure(cfg);
    return t;
  }

  private static final FieldDefault<SinkRecord> HASH = smt("trace.additional_infos.hash.enable", "boolean");
  private static final FieldDefault<SinkRecord> PARAMS = smt("trace.params.enable", "boolean");

  private static SinkRecord record(Object value) {
    return new SinkRecord("svcadm_prd_admin_api_application", 1, null, null, null, value, 2635204L, KAFKA_TS,
        TimestampType.CREATE_TIME);
  }

  @SuppressWarnings("unchecked")
  private static Map<String, Object> json(String s) {
    return (Map<String, Object>) JSON.toConnectData("t", s.getBytes(StandardCharsets.UTF_8)).value();
  }

  private static Object jsonValue(String s) {
    return json("{\"v\":" + s + "}").get("v");
  }

  /** {@code {"trace":{"additional_infos":{"hash":{"enable": v}}}}} 에 HASH 를 적용한 hash.enable 값. */
  @SuppressWarnings("unchecked")
  private static Object hashEnable(String v) {
    Map<String, Object> out = (Map<String, Object>) HASH.apply(record(json(
        "{\"trace\":{\"additional_infos\":{\"hash\":{\"enable\":" + v + "}}}}"))).value();
    Map<String, Object> trace = (Map<String, Object>) out.get("trace");
    Map<String, Object> ai = (Map<String, Object>) trace.get("additional_infos");
    return ((Map<String, Object>) ai.get("hash")).get("enable");
  }

  private static Stream<String> rows(String resource, int expected) throws Exception {
    try (var in = FieldDefaultConvertOnlyTest.class.getResourceAsStream("/" + resource);
         var r = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8))) {
      List<String> rows = r.lines().filter(l -> !l.isBlank()).toList();
      assertEquals(expected, rows.size());
      return rows.stream();
    }
  }

  // ── Logstash 7.10.2 대조표 ──────────────────────────────────────────────────

  static Stream<String> booleanRows() throws Exception {
    return rows("logstash-7.10.2-admin-api-boolean.jsonl", 153);
  }

  static Stream<String> integerRows() throws Exception {
    return rows("logstash-7.10.2-guarded-integer.jsonl", 74);
  }

  /**
   * JsonConverter 가 {@code -0.0} 을 {@code 0.0} 으로 읽는다(부호가 SMT 앞에서 사라진다) — 아래 별도 테스트.
   * Logstash 는 {@code "-0.0"} 이라 그대로 두고 ES boolean 이 거부해 문서를 잃는다. Connect 는 false 로 적재한다.
   */
  private static final java.util.Set<String> NEGATIVE_ZERO = java.util.Set.of("h_float_neg0", "p_float_neg0");

  @ParameterizedTest(name = "{0}")
  @MethodSource("booleanRows")
  @SuppressWarnings("unchecked")
  void Logstash_7_10_2_svcadm_admin_api_와_같다(String row) {
    Map<String, Object> r = json(row);
    Map<String, Object> input = (Map<String, Object>) r.get("in");
    Map<String, Object> expected = (Map<String, Object>) r.get("out");
    if (NEGATIVE_ZERO.contains((String) input.get("id"))) {
      return;
    }
    // 운영 conf 순서대로 두 필드
    Object out = PARAMS.apply(HASH.apply(record(input))).value();
    assertEquals(expected, out, (String) input.get("id"));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("integerRows")
  @SuppressWarnings("unchecked")
  void Logstash_7_10_2_조건부_integer_와_같다(String row) {
    Map<String, Object> r = json(row);
    Map<String, Object> input = (Map<String, Object>) r.get("in");
    Map<String, Object> expected = (Map<String, Object>) r.get("out");
    Object out = smt("a.b", "integer").apply(record(input)).value();
    assertEquals(expected, out, (String) input.get("id"));
  }

  @Test
  void 대조표_파이프라인은_운영_filter_원문이다() throws Exception {
    try (var in = getClass().getResourceAsStream("/logstash-7.10.2-admin-api-boolean.conf")) {
      String conf = new String(in.readAllBytes(), StandardCharsets.UTF_8);
      assertTrue(conf.contains("if [trace][additional_infos][hash][enable] {"));
      assertTrue(conf.contains("convert => { \"[trace][additional_infos][hash][enable]\" => \"boolean\" }"));
      assertTrue(conf.contains("if [trace][params][enable] {"));
      assertTrue(conf.contains("convert => { \"[trace][params][enable]\" => \"boolean\" }"));
    }
  }

  // ── 브리프 최소 사례 (대조표에도 있지만 읽기 쉽게 따로 둔다) ────────────────

  @Test
  void 정수_1_은_true_0_은_false() {
    assertEquals(true, hashEnable("1"));
    assertEquals(false, hashEnable("0"));
  }

  @Test
  void 문자열() {
    assertEquals(true, hashEnable("\"1\""));
    assertEquals(false, hashEnable("\"0\""));
    assertEquals(true, hashEnable("\"true\""));
    assertEquals(true, hashEnable("\"TRUE\""));
    assertEquals(false, hashEnable("\"False\""));
    assertEquals(true, hashEnable("\"yes\""));
    assertEquals(false, hashEnable("\"n\""));
    // if [f] 가 거짓이라 convert 하지 않는다 — 문자열 그대로
    assertEquals("false", hashEnable("\"false\""));
    assertEquals("", hashEnable("\"\""));
    // 어느 패턴에도 맞지 않으면 그대로
    assertEquals("2", hashEnable("\"2\""));
    assertEquals("1.00", hashEnable("\"1.00\""));
    assertEquals(" 1", hashEnable("\" 1\""));
    assertEquals("on", hashEnable("\"on\""));
  }

  @Test
  void 문자열은_Ruby_정규식처럼_줄_단위() {
    assertEquals(true, hashEnable("\"abc\\n1\""));
    assertEquals(true, hashEnable("\"1\\n0\""), "참 패턴을 먼저 본다");
    assertEquals(false, hashEnable("\"abc\\n0\""));
    assertEquals(true, hashEnable("\"1x0\""), ". 은 아무 글자");
    assertEquals("1\r", hashEnable("\"1\\r\""), "줄 끝은 \\n 만");
    assertEquals(true, hashEnable("\"x\\r\\n1\""));
    assertEquals(true, hashEnable("\"ye\\u017f\""), "유니코드 대소문자 무시(ſ = s)");
    assertEquals("ｔｒｕｅ", hashEnable("\"\\uff54\\uff52\\uff55\\uff45\""));
  }

  @Test
  void 다른_정수와_소수() {
    assertEquals(2L, hashEnable("2"));
    assertEquals(-1L, hashEnable("-1"));
    assertEquals(true, hashEnable("1.0"));
    assertEquals(false, hashEnable("0.0"));
    assertEquals(0.5, hashEnable("0.5"));
    assertEquals(1.5, hashEnable("1.5"));
    assertEquals(100.0, hashEnable("1E2"));
  }

  @Test
  void 음수_0_은_JsonConverter_가_부호를_잃어_false_가_된다() {
    // Logstash 7.10.2: -0.0 → 그대로(-0.0, ES 가 거부). Connect: JsonConverter 가 0.0 으로 읽어 false. SMT 로는 구분할 수 없다.
    assertEquals(0.0, jsonValue("-0.0"));
    assertEquals(false, hashEnable("-0.0"));
    // 값 자체로 -0.0 이 오면(다른 컨버터) Logstash 처럼 그대로 둔다
    Object neg0 = -0.0;
    assertSame(neg0, FieldDefault.toBoolean(neg0));
  }

  @Test
  void null_과_이미_boolean_인_값은_그대로() {
    assertNull(hashEnable("null"));
    assertEquals(true, hashEnable("true"));
    assertEquals(false, hashEnable("false"));
    var in = record(json("{\"trace\":{\"additional_infos\":{\"hash\":{\"enable\":true}}}}"));
    assertSame(in, HASH.apply(in), "이미 boolean 이면 레코드를 새로 만들지 않는다");
  }

  @Test
  void 배열은_원소마다_객체는_그대로() {
    assertEquals(Arrays.asList(true, null, false, "x", 2L, true, false, false, false, true, true),
        hashEnable("[1,null,0,\"x\",2,true,\"false\",\"\",false,\"1\",1.0]"));
    assertEquals(List.of(), hashEnable("[]"));
    assertEquals(List.of(List.of(1L)), hashEnable("[[1]]"));
    assertEquals(Map.of("a", 1L), hashEnable("{\"a\":1}"));
  }

  @Test
  void 필드가_없으면_아무것도_넣지_않는다() {
    var in = record(json("{\"trace\":{\"additional_infos\":{\"hash\":{\"other\":1}}},\"m\":\"x\"}"));
    var out = HASH.apply(in);
    assertSame(in, out);
    assertEquals(json("{\"trace\":{\"additional_infos\":{\"hash\":{\"other\":1}}},\"m\":\"x\"}"), out.value());
  }

  @Test
  void 경로_중간이_없으면_그대로() {
    for (String s : List.of("{\"m\":1}", "{\"trace\":{}}", "{\"trace\":{\"additional_infos\":{}}}")) {
      var in = record(json(s));
      assertSame(in, HASH.apply(in), s);
    }
  }

  @Test
  void 경로_중간이_Map_이_아니면_태그_없이_그대로() {
    for (String s : List.of(
        "{\"trace\":\"x\"}",
        "{\"trace\":{\"additional_infos\":null}}",
        "{\"trace\":{\"additional_infos\":1}}",
        "{\"trace\":{\"additional_infos\":{\"hash\":\"1\"}}}",
        "{\"trace\":{\"additional_infos\":{\"hash\":[{\"enable\":1}]}}}",
        "{\"trace\":{\"additional_infos\":[{\"hash\":{\"enable\":1}}]}}")) {
      var in = record(json(s));
      assertSame(in, HASH.apply(in), s);
    }
  }

  @Test
  void tombstone_과_Map_이_아닌_값은_그대로() {
    var tomb = record(null);
    assertSame(tomb, HASH.apply(tomb));
    var str = record("1");
    assertSame(str, HASH.apply(str));
  }

  @Test
  void Struct_는_지원하지_않는다() {
    Schema s = SchemaBuilder.struct().field("enable", Schema.INT32_SCHEMA).build();
    var r = new SinkRecord("t", 0, null, null, s, new Struct(s).put("enable", 1), 0L);
    assertThrows(DataException.class, () -> HASH.apply(r));
  }

  @Test
  void 원본_Map_을_바꾸지_않고_형제_키와_순서를_보존한다() {
    // JsonConverter 의 Map 은 순서를 지키지 않으므로 LinkedHashMap 으로 직접 만든다
    Map<String, Object> hash = new LinkedHashMap<>();
    hash.put("p", 1L);
    hash.put("enable", 1L);
    hash.put("q", 2L);
    Map<String, Object> ai = new LinkedHashMap<>();
    ai.put("hash", hash);
    Map<String, Object> trace = new LinkedHashMap<>();
    trace.put("x", 1L);
    trace.put("additional_infos", ai);
    trace.put("y", 2L);
    Map<String, Object> in = new LinkedHashMap<>();
    in.put("a", 1L);
    in.put("trace", trace);
    in.put("z", 3L);
    String before = in.toString();
    @SuppressWarnings("unchecked")
    Map<String, Object> out = (Map<String, Object>) HASH.apply(record(in)).value();
    assertEquals(before, in.toString());
    assertEquals("{a=1, trace={x=1, additional_infos={hash={p=1, enable=true, q=2}}, y=2}, z=3}", out.toString());
  }

  @Test
  void 다시_적용해도_같다() {
    for (String v : List.of("1", "0", "\"abc\\n1\"", "[1,0,\"x\"]", "2", "\"false\"")) {
      Object once = HASH.apply(record(json("{\"trace\":{\"additional_infos\":{\"hash\":{\"enable\":" + v + "}}}}"))).value();
      Object twice = HASH.apply(record(once)).value();
      assertEquals(once, twice, v);
    }
  }

  @Test
  void 조건부_integer_의_변환_실패는_mutate_error_태그() {
    var t = smt("a.b", "integer");
    var out = (Map<?, ?>) t.apply(record(json("{\"tags\":[\"x\"],\"a\":{\"b\":[{\"c\":1}]}}"))).value();
    assertEquals(List.of("x", "_mutate_error"), out.get("tags"));
    assertEquals(List.of(Map.of("c", 1L)), ((Map<?, ?>) out.get("a")).get("b"));
    // 조건 거짓이면 변환하지 않는다(기본값 모드와 다르다)
    var f = (Map<?, ?>) t.apply(record(json("{\"a\":{\"b\":\"false\"}}"))).value();
    assertEquals("false", ((Map<?, ?>) f.get("a")).get("b"));
  }

  // ── 설정 ────────────────────────────────────────────────────────────────

  @Test
  void 설정() {
    // default 를 빼면 convert 를 반드시 적는다(default 를 빠뜨린 실수 방지)
    var noConvert = new FieldDefault.Value<SinkRecord>();
    assertThrows(ConfigException.class, () -> noConvert.configure(Map.of("field", "a.b")));
    // boolean 은 default 없이만
    var withDefault = new FieldDefault.Value<SinkRecord>();
    assertThrows(ConfigException.class,
        () -> withDefault.configure(Map.of("field", "a.b", "default", "true", "convert", "boolean")));
    var bad = new FieldDefault.Value<SinkRecord>();
    assertThrows(ConfigException.class, () -> bad.configure(Map.of("field", "a.b", "convert", "float")));
    var empty = new FieldDefault.Value<SinkRecord>();
    assertThrows(ConfigException.class, () -> empty.configure(Map.of("field", "a.b", "convert", "boolean", "default", "")));
    // 기존 설정(default + integer, convert 생략 시 integer)은 그대로 된다
    var legacy = new FieldDefault.Value<SinkRecord>();
    legacy.configure(Map.of("field", "app.sdk_version_code", "default", "1"));
  }

  @Test
  void toBoolean_은_JsonConverter_값_타입과_일관() {
    assertTrue(jsonValue("1") instanceof Long);
    assertTrue(jsonValue("1.0") instanceof Double);
    assertEquals(true, FieldDefault.toBoolean(jsonValue("1")));
    assertEquals(true, FieldDefault.toBoolean(1));
    assertEquals(false, FieldDefault.toBoolean((short) 0));
    assertEquals(true, FieldDefault.toBoolean(BigInteger.ONE));
    assertEquals(false, FieldDefault.toBoolean(BigInteger.ZERO));
    assertEquals(true, FieldDefault.toBoolean(new BigDecimal("1.00")));
    assertEquals(false, FieldDefault.toBoolean(0.0f));
    Object two = BigInteger.TWO;
    assertSame(two, FieldDefault.toBoolean(two));
    Object neg0 = -0.0;
    assertSame(neg0, FieldDefault.toBoolean(neg0));
    assertFalse((Boolean) FieldDefault.toBoolean(""));
  }

  // ── 체인: hashEnable → paramsEnable → LogstashTimestamp(millis) → DateShardedTopic(UTC) ─────────

  @Test
  void svcadm_admin_api_체인() {
    var ts = new LogstashTimestamp.Value<SinkRecord>();
    ts.configure(Map.of());
    var shard = new DateShardedTopic<SinkRecord>();
    shard.configure(Map.of("date.field", "@timestamp", "timezone", "UTC", "separator", "-",
        "table.prefix", "test_svcadm_prd_admin_api_application"));

    Map<String, Object> in = new LinkedHashMap<>(json(
        "{\"@timestamp\":\"2026-11-17T04:30:58.123456Z\",\"trace\":{\"params\":{\"enable\":\"true\"},"
            + "\"additional_infos\":{\"hash\":{\"enable\":1}}}}"));
    var r = shard.apply(ts.apply(PARAMS.apply(HASH.apply(record(in)))));
    var v = (Map<?, ?>) r.value();
    assertEquals("test_svcadm_prd_admin_api_application-20261117", r.topic());
    assertEquals("2026-11-17T04:30:58.123Z", v.get("@timestamp"));
    var trace = (Map<?, ?>) v.get("trace");
    assertEquals(true, ((Map<?, ?>) ((Map<?, ?>) trace.get("additional_infos")).get("hash")).get("enable"));
    assertEquals(true, ((Map<?, ?>) trace.get("params")).get("enable"));

    // LogstashTimestamp 를 앞에 둬도 같다(서로 다른 필드만 건드린다)
    var swapped = shard.apply(PARAMS.apply(HASH.apply(ts.apply(record(in)))));
    assertEquals(r.topic(), swapped.topic());
    assertEquals(v, swapped.value());
  }
}
