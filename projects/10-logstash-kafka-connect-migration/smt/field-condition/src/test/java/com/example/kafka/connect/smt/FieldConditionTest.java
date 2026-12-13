package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.json.JsonConverter;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.transforms.Filter;
import org.apache.kafka.connect.transforms.Transformation;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;

import java.io.BufferedReader;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.math.BigInteger;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Stream;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * {@code true} = 조건이 모두 참 = Filter 가 버린다.
 *
 * <p>기대값은 공식 이미지 logstash:7.10.2 와 logstash:8.9.1 에 {@code logstash-conditions.conf} 를 넣고
 * 같은 입력 134건을 돌린 출력이다(2026-11-13, 두 버전 출력이 전부 같음). 표는
 * {@code logstash-7.10.2-8.9.1-conditions.jsonl} — 줄마다 입력과 "참이 된 조건 라벨" 목록이다.
 */
class FieldConditionTest {

  /** 2026-11-12T10:00:00.123Z */
  private static final long KAFKA_TS = 1794477600123L;

  private static final JsonConverter JSON = new JsonConverter();

  static {
    JSON.configure(Map.of("schemas.enable", "false"), false);
  }

  private static FieldCondition<SinkRecord> pred(String... kv) {
    Map<String, String> cfg = new HashMap<>();
    for (int i = 0; i < kv.length; i += 2) {
      cfg.put(kv[i], kv[i + 1]);
    }
    FieldCondition<SinkRecord> p = new FieldCondition<>();
    p.configure(cfg);
    return p;
  }

  /** 조건 하나짜리. value 가 null 이면 넣지 않는다. */
  private static FieldCondition<SinkRecord> one(String field, String op, String value, String type) {
    List<String> kv = new ArrayList<>(List.of("conditions", "c", "conditions.c.field", field, "conditions.c.op", op));
    if (value != null) {
      kv.addAll(List.of("conditions.c.value", value));
    }
    if (type != null) {
      kv.addAll(List.of("conditions.c.value.type", type));
    }
    return pred(kv.toArray(String[]::new));
  }

  private static SinkRecord record(Object value) {
    return new SinkRecord("service-a", 0, null, null, null, value, 42L, KAFKA_TS, TimestampType.CREATE_TIME);
  }

  /** 워커의 JsonConverter(schemas.enable=false)가 만드는 값과 같은 Map. */
  @SuppressWarnings("unchecked")
  private static Map<String, Object> json(String s) {
    return (Map<String, Object>) JSON.toConnectData("service-a", s.getBytes(StandardCharsets.UTF_8)).value();
  }

  private static boolean test(FieldCondition<SinkRecord> p, String json) {
    return p.test(record(json(json)));
  }

  // ── 운영 conf 3가지 ────────────────────────────────────────────────────────

  /** service-c coupon stg: {@code if ![pod_name] { drop {} }} */
  private static FieldCondition<SinkRecord> case1() {
    return one("pod_name", "missing", null, null);
  }

  /** service-a applog: {@code if [app][version_code] == 10269 { if [name] =~ "image_load::" { drop { } } }} */
  private static FieldCondition<SinkRecord> case2() {
    return pred(
        "conditions", "version,name",
        "conditions.version.field", "app.version_code",
        "conditions.version.op", "equals",
        "conditions.version.value", "10269",
        "conditions.version.value.type", "integer",
        "conditions.name.field", "name",
        "conditions.name.op", "regex",
        "conditions.name.value", "image_load::");
  }

  /** gateway_rsyslog: {@code if "zero metrics" in [message] { drop { } }} */
  private static FieldCondition<SinkRecord> case3() {
    return one("message", "contains", "zero metrics", null);
  }

  // ── Logstash 대조표 ────────────────────────────────────────────────────────

  /** {@code logstash-conditions.conf} 의 라벨 → 같은 뜻의 설정. */
  private static final Map<String, FieldCondition<SinkRecord>> BY_LABEL = new LinkedHashMap<>();

  static {
    BY_LABEL.put("missing", one("f", "missing", null, null));
    BY_LABEL.put("exists", one("f", "exists", null, null));
    BY_LABEL.put("eq_int", one("f", "equals", "10269", "integer"));
    BY_LABEL.put("eq_str", one("f", "equals", "10269", "string"));
    BY_LABEL.put("eq_empty", one("f", "equals", "", "string"));
    BY_LABEL.put("eq_zm", one("f", "equals", "zero metrics", "string"));
    BY_LABEL.put("regex", one("f", "regex", "image_load::", null));
    BY_LABEL.put("regex_lit", one("f", "regex", "image_load::", null));
    BY_LABEL.put("regex_anch", one("f", "regex", "^1026\\d$", null));
    BY_LABEL.put("in", one("f", "contains", "zero metrics", null));
    BY_LABEL.put("in_numstr", one("f", "contains", "10269", "string"));
    BY_LABEL.put("in_int", one("f", "contains", "10269", "integer"));
    BY_LABEL.put("n_missing", one("a.b", "missing", null, null));
    BY_LABEL.put("n_exists", one("a.b", "exists", null, null));
    BY_LABEL.put("n_eq_int", one("a.b", "equals", "10269", "integer"));
    BY_LABEL.put("n3_missing", one("a.b.c", "missing", null, null));
    BY_LABEL.put("regex_bol", one("f", "regex", "^image", null));
    BY_LABEL.put("regex_eol", one("f", "regex", "load::$", null));
    BY_LABEL.put("regex_dot", one("f", "regex", "a.image", null));
    BY_LABEL.put("regex_ci", one("f", "regex", "(?i)image_load::", null));
    BY_LABEL.put("eq_zero", one("f", "equals", "0", "integer"));
    BY_LABEL.put("eq_neg", one("f", "equals", "-10269", "integer"));
    BY_LABEL.put("eq_big", one("f", "equals", "9007199254740993", "integer"));
    BY_LABEL.put("eq_false_str", one("f", "equals", "false", "string"));
    BY_LABEL.put("in_false", one("f", "contains", "false", "string"));
    BY_LABEL.put("idx_exists", one("a.0", "exists", null, null));
    BY_LABEL.put("idx_eq", one("a.0.b", "equals", "10269", "integer"));
    BY_LABEL.put("idx_neg", one("a.-1", "exists", null, null));
    BY_LABEL.put("idx1", one("a.1", "exists", null, null));
    BY_LABEL.put("case1", case1());
    BY_LABEL.put("case2", case2());
    BY_LABEL.put("case3", case3());
  }

  private static List<String> resourceLines(String name) throws IOException {
    try (var in = FieldConditionTest.class.getResourceAsStream("/" + name);
         var r = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8))) {
      return r.lines().filter(l -> !l.isBlank()).toList();
    }
  }

  static Stream<String> logstashRows() throws IOException {
    List<String> rows = resourceLines("logstash-7.10.2-8.9.1-conditions.jsonl");
    assertEquals(134, rows.size());
    return rows.stream();
  }

  @Test
  void 라벨_목록이_Logstash_파이프라인과_같다() throws IOException {
    Set<String> inConf = new TreeSet<>();
    Matcher m = Pattern.compile("\\[r]\\[([a-z0-9_]+)]").matcher(String.join("\n", resourceLines("logstash-conditions.conf")));
    while (m.find()) {
      inConf.add(m.group(1));
    }
    assertEquals(32, inConf.size());
    assertEquals(inConf, new TreeSet<>(BY_LABEL.keySet()));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("logstashRows")
  @SuppressWarnings("unchecked")
  void Logstash_7_10_2_와_8_9_1_과_같다(String row) {
    Map<String, Object> r = json(row);
    Map<String, Object> in = (Map<String, Object>) r.get("in");
    Set<String> expected = new TreeSet<>((List<String>) r.get("true"));
    Set<String> actual = new TreeSet<>();
    BY_LABEL.forEach((label, p) -> {
      if (p.test(record(in))) {
        actual.add(label);
      }
    });
    assertEquals(expected, actual, String.valueOf(in));
  }

  @Test
  void 대조표가_세_가지_운영_조건의_참과_거짓을_모두_지난다() throws IOException {
    Map<String, int[]> seen = new HashMap<>();
    for (String row : resourceLines("logstash-7.10.2-8.9.1-conditions.jsonl")) {
      List<?> t = (List<?>) json(row).get("true");
      for (String c : List.of("case1", "case2", "case3")) {
        seen.computeIfAbsent(c, k -> new int[2])[t.contains(c) ? 0 : 1]++;
      }
    }
    seen.forEach((c, n) -> assertTrue(n[0] >= 2 && n[1] >= 2, c + " " + Arrays.toString(n)));
  }

  // ── 운영 조건 3가지 (읽기 쉬운 형태로 한 번 더) ─────────────────────────────

  @Test
  void case1_pod_name_이_없으면_버린다() {
    var p = case1();
    assertTrue(test(p, "{\"message\":\"x\"}"));
    assertTrue(test(p, "{\"pod_name\":null}"));
    assertTrue(test(p, "{\"pod_name\":\"\"}"));
    assertTrue(test(p, "{\"pod_name\":false}"));
    assertTrue(test(p, "{\"pod_name\":\"false\"}"));          // Logstash 는 문자열 "false" 도 거짓으로 본다
    assertTrue(test(p, "{\"kubernetes\":{\"pod_name\":\"p\"}}")); // 다른 위치의 같은 이름은 보지 않는다
    assertFalse(test(p, "{\"pod_name\":\"coupon-admin-7d9f-abcde\"}"));
    assertFalse(test(p, "{\"pod_name\":\" \"}"));
    assertFalse(test(p, "{\"pod_name\":0}"));
    assertFalse(test(p, "{\"pod_name\":[]}"));
    assertFalse(test(p, "{\"pod_name\":{}}"));
  }

  @Test
  void case2_버전과_이름이_모두_맞아야_버린다() {
    var p = case2();
    assertTrue(test(p, "{\"app\":{\"version_code\":10269},\"name\":\"image_load::start\"}"));
    assertTrue(test(p, "{\"app\":{\"version_code\":10269},\"name\":\"x::image_load::y\"}"));
    assertFalse(test(p, "{\"app\":{\"version_code\":10269},\"name\":\"app_open\"}"));
    assertFalse(test(p, "{\"app\":{\"version_code\":10268},\"name\":\"image_load::start\"}"));
    assertFalse(test(p, "{\"app\":{\"version_code\":\"10269\"},\"name\":\"image_load::start\"}")); // 문자열 버전
    assertFalse(test(p, "{\"app\":{\"version_code\":10269.0},\"name\":\"image_load::start\"}"));   // 실수
    assertFalse(test(p, "{\"app\":{\"version_code\":10269}}"));
    assertFalse(test(p, "{\"name\":\"image_load::start\"}"));
    assertFalse(test(p, "{\"app\":\"x\",\"name\":\"image_load::start\"}"));
    assertFalse(test(p, "{\"app\":{\"version_code\":10269},\"name\":\"image_load:start\"}"));
    assertFalse(test(p, "{\"app\":{\"version_code\":10269},\"name\":[\"image_load::start\"]}"));
  }

  @Test
  void case3_message_에_문구가_들어_있으면_버린다() {
    var p = case3();
    assertTrue(test(p, "{\"message\":\"gateway: zero metrics collected\"}"));
    assertTrue(test(p, "{\"message\":[\"zero metrics\"]}"));
    assertFalse(test(p, "{\"message\":[\"x zero metrics y\"]}")); // 배열은 원소 일치
    assertFalse(test(p, "{\"message\":\"Zero metrics\"}"));
    assertFalse(test(p, "{\"message\":\"zero  metrics\"}"));
    assertFalse(test(p, "{\"message\":{\"zero metrics\":1}}"));
    assertFalse(test(p, "{\"message\":42}"));
    assertFalse(test(p, "{}"));
  }

  // ── AND ───────────────────────────────────────────────────────────────────

  @Test
  void 조건_셋은_전부_참일_때만_참이다() {
    var p = pred(
        "conditions", "a, b ,c",
        "conditions.a.field", "x", "conditions.a.op", "exists",
        "conditions.b.field", "y", "conditions.b.op", "equals", "conditions.b.value", "v", "conditions.b.value.type", "string",
        "conditions.c.field", "z", "conditions.c.op", "missing");
    for (int mask = 0; mask < 8; mask++) {
      Map<String, Object> v = new HashMap<>();
      v.put("x", (mask & 1) != 0 ? 1L : null);
      v.put("y", (mask & 2) != 0 ? "v" : "w");
      v.put("z", (mask & 4) != 0 ? null : "here");
      assertEquals(mask == 7, p.test(record(v)), "mask=" + mask);
    }
  }

  @Test
  void 같은_필드에_조건_둘() {
    var p = pred(
        "conditions", "has,notInternal",
        "conditions.has.field", "name", "conditions.has.op", "regex", "conditions.has.value", "^image_",
        "conditions.notInternal.field", "name", "conditions.notInternal.op", "regex", "conditions.notInternal.value", "^(?!image_internal)");
    assertTrue(test(p, "{\"name\":\"image_load\"}"));
    assertFalse(test(p, "{\"name\":\"image_internal_x\"}"));
  }

  // ── 값 타입 경계 ──────────────────────────────────────────────────────────

  @Test
  void 정수_비교는_정수_타입만_같다() {
    assertTrue(FieldCondition.integerEquals(10269L, 10269));
    assertTrue(FieldCondition.integerEquals(10269, 10269));
    assertTrue(FieldCondition.integerEquals((short) 7, 7));
    assertTrue(FieldCondition.integerEquals((byte) 7, 7));
    assertTrue(FieldCondition.integerEquals(BigInteger.valueOf(10269), 10269));
    assertTrue(FieldCondition.integerEquals(Long.MIN_VALUE, Long.MIN_VALUE));
    assertFalse(FieldCondition.integerEquals(BigInteger.ONE.shiftLeft(64), 0)); // 하위 64비트가 0 이어도 다르다
    assertFalse(FieldCondition.integerEquals(BigInteger.ONE.shiftLeft(63), Long.MIN_VALUE));
    assertFalse(FieldCondition.integerEquals(10269.0, 10269));
    assertFalse(FieldCondition.integerEquals(10269.0f, 10269));
    assertFalse(FieldCondition.integerEquals("10269", 10269));
    assertFalse(FieldCondition.integerEquals(true, 1));
    assertFalse(FieldCondition.integerEquals(null, 0));
  }

  @Test
  void 참_거짓_규칙() {
    for (Object falsy : new Object[] {null, false, "", "false"}) {
      assertFalse(FieldCondition.truthy(falsy), String.valueOf(falsy));
    }
    for (Object truthy : new Object[] {true, 0, 0L, 0.0, " ", "0", "False", "FALSE", " false", "null",
        List.of(), Map.of(), List.of("false")}) {
      assertTrue(FieldCondition.truthy(truthy), String.valueOf(truthy));
    }
  }

  @Test
  void value_의_앞뒤_공백을_지우지_않는다() {
    var p = one("m", "contains", " zero ", null);
    assertTrue(test(p, "{\"m\":\"a zero b\"}"));
    assertFalse(test(p, "{\"m\":\"zero\"}"));
    var eq = one("m", "equals", " x", "string");
    assertTrue(test(eq, "{\"m\":\" x\"}"));
    assertFalse(test(eq, "{\"m\":\"x\"}"));
  }

  @Test
  void integer_value_는_앞뒤_공백과_op_대소문자를_허용한다() {
    var p = pred("conditions", "c", "conditions.c.field", " v ", "conditions.c.op", " Equals ",
        "conditions.c.value", " 5 ", "conditions.c.value.type", "INTEGER");
    assertTrue(test(p, "{\"v\":5}"));
  }

  // ── 중첩 경로 ─────────────────────────────────────────────────────────────

  @Test
  void 경로_중간이_객체가_아니면_없음이다() {
    var missing = one("a.b.c", "missing", null, null);
    var eq = one("a.b.c", "equals", "1", "integer");
    for (String v : new String[] {"{}", "{\"a\":null}", "{\"a\":5}", "{\"a\":\"s\"}", "{\"a\":{\"b\":\"s\"}}",
        "{\"a\":{\"b\":[]}}", "{\"a\":[{\"b\":{\"c\":1}}]}", "{\"a.b.c\":1}", "{\"a\":{\"b.c\":1}}"}) {
      assertTrue(test(missing, v), v);
      assertFalse(test(eq, v), v);
    }
    assertTrue(test(eq, "{\"a\":{\"b\":{\"c\":1}}}"));
    assertFalse(test(missing, "{\"a\":{\"b\":{\"c\":1}}}"));
  }

  @Test
  void 배열은_숫자_조각을_인덱스로_읽는다() {
    assertTrue(test(one("a.1.k", "equals", "v", "string"), "{\"a\":[1,{\"k\":\"v\"}]}"));
    assertTrue(test(one("a.-1", "equals", "3", "integer"), "{\"a\":[1,2,3]}"));
    assertTrue(test(one("a.3", "missing", null, null), "{\"a\":[1,2,3]}"));
    assertTrue(test(one("a.-4", "missing", null, null), "{\"a\":[1,2,3]}"));
    assertTrue(test(one("a.x", "missing", null, null), "{\"a\":[1,2,3]}"));
    assertTrue(test(one("a.0", "equals", "x", "string"), "{\"a\":{\"0\":\"x\"}}")); // 객체면 키 "0"
  }

  // ── tombstone, Map 아닌 값, Struct ────────────────────────────────────────

  @Test
  void tombstone_과_Map_이_아닌_값은_어떤_조건이든_통과() {
    for (var p : List.of(case1(), case2(), case3(), one("f", "exists", null, null))) {
      assertFalse(p.test(record(null)));
      assertFalse(p.test(record("zero metrics")));
      assertFalse(p.test(record(List.of("zero metrics"))));
      assertFalse(p.test(record(10269L)));
    }
  }

  @Test
  void 빈_Map_은_판정한다() {
    assertTrue(case1().test(record(Map.of())));
    assertFalse(case2().test(record(Map.of())));
  }

  @Test
  void Struct_를_읽는다() {
    Schema app = SchemaBuilder.struct().field("version_code", Schema.OPTIONAL_INT32_SCHEMA).build();
    Schema schema = SchemaBuilder.struct()
        .field("app", app)
        .field("name", Schema.OPTIONAL_STRING_SCHEMA)
        .field("pod_name", Schema.OPTIONAL_STRING_SCHEMA)
        .field("tags", SchemaBuilder.array(Schema.STRING_SCHEMA).optional().build())
        .build();
    Struct hit = new Struct(schema).put("app", new Struct(app).put("version_code", 10269)).put("name", "image_load::a")
        .put("tags", List.of("a", "zero metrics"));
    Struct miss = new Struct(schema).put("app", new Struct(app).put("version_code", 1)).put("name", "image_load::a")
        .put("pod_name", "p");
    assertTrue(case2().test(record(hit)));
    assertFalse(case2().test(record(miss)));
    assertTrue(case1().test(record(hit)));   // 값이 null
    assertFalse(case1().test(record(miss)));
    assertTrue(one("no_such_field", "missing", null, null).test(record(hit))); // 스키마에 없음 — 예외 없이 없음
    assertTrue(one("app.no_such", "missing", null, null).test(record(hit)));
    assertTrue(one("tags", "contains", "zero metrics", null).test(record(hit)));
    assertTrue(one("tags.-1", "equals", "zero metrics", "string").test(record(hit)));
  }

  @Test
  void 레코드를_바꾸지_않고_같은_입력에_같은_결과() {
    Map<String, Object> v = json("{\"app\":{\"version_code\":10269},\"name\":\"image_load::a\",\"l\":[1,2]}");
    Map<String, Object> copy = json("{\"app\":{\"version_code\":10269},\"name\":\"image_load::a\",\"l\":[1,2]}");
    var p = case2();
    for (int i = 0; i < 3; i++) {
      assertTrue(p.test(record(v)));
    }
    assertEquals(copy, v);
    // 레코드 시각·오프셋·토픽이 달라도 판정이 같다
    assertTrue(p.test(new SinkRecord("other", 3, null, null, null, v, 0L, null, TimestampType.NO_TIMESTAMP_TYPE)));
  }

  // ── 잘못된 설정 ───────────────────────────────────────────────────────────

  private static void bad(String... kv) {
    assertThrows(ConfigException.class, () -> pred(kv), Arrays.toString(kv));
  }

  @Test
  void 잘못된_설정은_ConfigException() {
    bad();                                                                    // conditions 없음
    bad("conditions", "");
    bad("conditions", "a,a", "conditions.a.field", "f", "conditions.a.op", "exists");
    bad("conditions", "a.b", "conditions.a.b.field", "f", "conditions.a.b.op", "exists");
    bad("conditions", "a,,b", "conditions.a.field", "f", "conditions.a.op", "exists",
        "conditions.b.field", "f", "conditions.b.op", "exists");
    bad("conditions", "a");                                                   // field 없음
    bad("conditions", "a", "conditions.a.field", "f");                        // op 없음
    bad("conditions", "a", "conditions.a.field", " ", "conditions.a.op", "exists");
    bad("conditions", "a", "conditions.a.field", "a..b", "conditions.a.op", "exists");
    bad("conditions", "a", "conditions.a.field", ".a", "conditions.a.op", "exists");
    bad("conditions", "a", "conditions.a.field", "a.", "conditions.a.op", "exists");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "eq");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "");
    // 연산에 맞지 않는 키
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "missing", "conditions.a.value", "x");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "exists", "conditions.a.value.type", "string");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "regex", "conditions.a.value", "x",
        "conditions.a.value.type", "string");
    // value / value.type
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "equals", "conditions.a.value.type", "string");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "equals", "conditions.a.value", "10269"); // type 필수
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "equals", "conditions.a.value", "1",
        "conditions.a.value.type", "long");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "equals", "conditions.a.value", "1.5",
        "conditions.a.value.type", "integer");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "equals", "conditions.a.value", "9223372036854775808",
        "conditions.a.value.type", "integer");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "equals", "conditions.a.value", "",
        "conditions.a.value.type", "integer");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "contains");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "contains", "conditions.a.value", "");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "contains", "conditions.a.value", "x",
        "conditions.a.value.type", "integer");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "regex");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "regex", "conditions.a.value", "");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "regex", "conditions.a.value", "(unclosed");
    // 오타: 목록에 없는 별칭, 모르는 접미사
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "exists",
        "conditions.b.field", "g", "conditions.b.op", "exists");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "exists", "conditions.a.fields", "g");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "exists", "conditions.a", "g");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "equals", "conditions.a.value", "1",
        "conditions.a.value.typ", "integer");
  }

  @Test
  void conditions_밖의_키는_무시한다() {
    // Connect 는 predicates.<별칭>.* 를 그대로 넘긴다(type 포함).
    var p = pred("type", FieldCondition.class.getName(), "conditions", "a",
        "conditions.a.field", "f", "conditions.a.op", "exists");
    assertTrue(test(p, "{\"f\":1}"));
  }

  @Test
  void 빈_문자열과의_equals_는_허용한다() {
    var p = one("f", "equals", "", "string");
    assertTrue(test(p, "{\"f\":\"\"}"));
    assertFalse(test(p, "{\"f\":null}"));
    assertFalse(test(p, "{}"));
  }

  @Test
  void config_와_toString() {
    var p = case2();
    assertNotNull(p.config().configKeys().get("conditions"));
    assertEquals("FieldCondition{app.version_code equals 10269 AND name regex /image_load::/}", p.toString());
    assertEquals("FieldCondition{message contains \"zero metrics\"}", case3().toString());
    assertEquals("FieldCondition{pod_name missing}", case1().toString());
    p.close();
  }

  // ── op=type (TICKET) ─────────────────────────────────────────────────

  private static final String[] TYPES = {"boolean", "integer", "float", "number", "string", "object", "array", "null"};

  /** JSON 값 → 참이 되는 타입 이름. 워커와 같은 JsonConverter 로 읽는다. */
  static Stream<Object[]> typeRows() {
    return Stream.of(
        new Object[] {"true", Set.of("boolean")},
        new Object[] {"false", Set.of("boolean")},
        new Object[] {"0", Set.of("integer", "number")},
        new Object[] {"-10269", Set.of("integer", "number")},
        new Object[] {"9223372036854775807", Set.of("integer", "number")},
        new Object[] {"1.5", Set.of("float", "number")},
        new Object[] {"1.0", Set.of("float", "number")},
        new Object[] {"1e3", Set.of("float", "number")},
        new Object[] {"\"\"", Set.of("string")},
        new Object[] {"\"true\"", Set.of("string")},
        new Object[] {"\"10269\"", Set.of("string")},
        new Object[] {"{}", Set.of("object")},
        new Object[] {"{\"landing_url\":\"u\"}", Set.of("object")},
        new Object[] {"[]", Set.of("array")},
        new Object[] {"[true]", Set.of("array")},
        new Object[] {"null", Set.of("null")});
  }

  @ParameterizedTest(name = "{0} → {1}")
  @MethodSource("typeRows")
  void type_은_JSON_값_타입별로_하나만_또는_number_와_함께_참이다(String json, Set<String> expected) {
    for (String t : TYPES) {
      var p = one("trace.params.push", "type", t, null);
      boolean got = test(p, "{\"trace\":{\"params\":{\"push\":" + json + "}}}");
      assertEquals(expected.contains(t), got, json + " type " + t);
    }
  }

  @Test
  void JsonConverter_가_만드는_Java_타입() {
    Map<String, Object> v = json("{\"i\":1,\"f\":1.0,\"e\":1e3,\"o\":{},\"a\":[]}");
    assertEquals(Long.class, v.get("i").getClass());
    assertEquals(Double.class, v.get("f").getClass());
    assertEquals(Double.class, v.get("e").getClass());
    assertTrue(v.get("o") instanceof Map);
    assertTrue(v.get("a") instanceof List);
  }

  @Test
  void type_은_키_없음과_null_을_구분한다() {
    var isNull = one("a.b", "type", "null", null);
    assertTrue(test(isNull, "{\"a\":{\"b\":null}}"));
    assertFalse(test(isNull, "{\"a\":{}}"));        // 키 없음
    assertFalse(test(isNull, "{\"a\":null}"));      // 중간이 null
    assertFalse(test(isNull, "{\"a\":\"s\"}"));     // 중간이 스칼라
    assertFalse(test(isNull, "{}"));                // 중간 없음
    // missing 은 둘 다 참(Logstash 와 같음, 바뀌지 않음)
    var missing = one("a.b", "missing", null, null);
    assertTrue(test(missing, "{\"a\":{\"b\":null}}"));
    assertTrue(test(missing, "{\"a\":{}}"));
    // 키가 없으면 어떤 타입과도 맞지 않는다
    for (String t : TYPES) {
      assertFalse(test(one("a.b", "type", t, null), "{\"a\":{}}"), t);
      assertFalse(test(one("a.b", "type", t, null), "{\"a\":1}"), t);
      assertFalse(test(one("a.b", "type", t, null), "{\"a\":[1]}"), t);
    }
  }

  @Test
  void type_은_배열_인덱스를_읽고_범위_밖은_없음이다() {
    assertTrue(test(one("a.0", "type", "boolean", null), "{\"a\":[true]}"));
    assertTrue(test(one("a.-1", "type", "null", null), "{\"a\":[true,null]}"));
    assertFalse(test(one("a.2", "type", "null", null), "{\"a\":[true,null]}"));
    assertFalse(test(one("a.x", "type", "null", null), "{\"a\":[true,null]}"));
  }

  @Test
  void type_은_쉼표로_여럿을_받으면_하나라도_맞을_때_참() {
    var notObject = one("p", "type", "boolean, string ,number,array,null", null);
    assertTrue(test(notObject, "{\"p\":true}"));
    assertTrue(test(notObject, "{\"p\":\"x\"}"));
    assertTrue(test(notObject, "{\"p\":null}"));
    assertFalse(test(notObject, "{\"p\":{\"a\":1}}"));
    assertFalse(test(notObject, "{}"));
    assertTrue(test(one("p", "type", "BOOLEAN", null), "{\"p\":false}")); // 대소문자 무시
  }

  @Test
  void type_과_다른_조건을_AND_로_묶는다() {
    var p = pred(
        "conditions", "push,name",
        "conditions.push.field", "trace.params.push",
        "conditions.push.op", "type",
        "conditions.push.value", "boolean",
        "conditions.name.field", "name",
        "conditions.name.op", "equals",
        "conditions.name.value", "launch",
        "conditions.name.value.type", "string");
    assertTrue(test(p, "{\"name\":\"launch\",\"trace\":{\"params\":{\"push\":true}}}"));
    assertFalse(test(p, "{\"name\":\"other\",\"trace\":{\"params\":{\"push\":true}}}"));
    assertFalse(test(p, "{\"name\":\"launch\",\"trace\":{\"params\":{\"push\":{\"message\":\"m\"}}}}"));
  }

  @Test
  void type_은_Struct_를_읽는다() {
    Schema params = SchemaBuilder.struct()
        .field("push", Schema.OPTIONAL_BOOLEAN_SCHEMA)
        .field("n", Schema.OPTIONAL_INT32_SCHEMA)
        .field("d", Schema.OPTIONAL_FLOAT64_SCHEMA)
        .field("s", Schema.OPTIONAL_STRING_SCHEMA)
        .field("l", SchemaBuilder.array(Schema.STRING_SCHEMA).optional().build())
        .field("m", SchemaBuilder.map(Schema.STRING_SCHEMA, Schema.STRING_SCHEMA).optional().build())
        .field("b", Schema.OPTIONAL_BYTES_SCHEMA)
        .optional()
        .build();
    Schema schema = SchemaBuilder.struct().field("params", params).build();
    Struct v = new Struct(schema).put("params", new Struct(params).put("push", true).put("n", 3).put("d", 1.5)
        .put("s", "x").put("l", List.of("a")).put("m", Map.of("k", "v")).put("b", new byte[] {1}));
    assertTrue(one("params.push", "type", "boolean", null).test(record(v)));
    assertTrue(one("params.n", "type", "integer", null).test(record(v)));
    assertTrue(one("params.d", "type", "float", null).test(record(v)));
    assertTrue(one("params.s", "type", "string", null).test(record(v)));
    assertTrue(one("params.l", "type", "array", null).test(record(v)));
    assertTrue(one("params.m", "type", "object", null).test(record(v)));
    assertTrue(one("params", "type", "object", null).test(record(v)));
    for (String t : TYPES) {
      assertFalse(one("params.b", "type", t, null).test(record(v)), "BYTES 는 어느 타입과도 맞지 않는다: " + t);
      assertFalse(one("params.no_such", "type", t, null).test(record(v)), "스키마에 없음 = 키 없음: " + t);
    }
    Struct nulls = new Struct(schema).put("params", new Struct(params));
    assertTrue(one("params.push", "type", "null", null).test(record(nulls))); // 스키마에 있고 값이 null
    assertTrue(one("params", "type", "null", null).test(record(new Struct(schema))));
    assertFalse(one("params.push", "type", "null", null).test(record(new Struct(schema)))); // 중간이 null
  }

  @Test
  void type_은_tombstone_과_Map_이_아닌_값을_통과시킨다() {
    for (String t : TYPES) {
      var p = one("f", "type", t, null);
      assertFalse(p.test(record(null)), t);
      assertFalse(p.test(record("s")), t);
      assertFalse(p.test(record(List.of(true))), t);
    }
  }

  @Test
  void type_의_잘못된_설정은_ConfigException() {
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "type");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "type", "conditions.a.value", "");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "type", "conditions.a.value", " ");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "type", "conditions.a.value", "bool");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "type", "conditions.a.value", "boolean,");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "type", "conditions.a.value", "long");
    bad("conditions", "a", "conditions.a.field", "f", "conditions.a.op", "type", "conditions.a.value", "boolean",
        "conditions.a.value.type", "string");
  }

  @Test
  void type_의_toString() {
    assertEquals("FieldCondition{trace.params.push type [boolean]}", one("trace.params.push", "type", "boolean", null).toString());
    assertEquals("FieldCondition{p type [array, boolean]}", one("p", "type", "boolean,array", null).toString());
  }

  // ── 체인: Filter(FieldCondition) → LogstashTimestamp → DateShardedTopic ───

  private static SinkRecord chain(FieldCondition<SinkRecord> p, String precision, SinkRecord r) {
    Filter<SinkRecord> filter = new Filter<>();
    filter.configure(Map.of());
    SinkRecord out = p.test(r) ? filter.apply(r) : r; // TransformationStage 와 같이
    if (out == null) {
      return null;
    }
    Transformation<SinkRecord> ts = new LogstashTimestamp.Value<>();
    ts.configure(Map.of("precision", precision));
    DateShardedTopic<SinkRecord> shard = new DateShardedTopic<>();
    shard.configure(Map.of("date.field", "@timestamp", "timezone", "UTC", "separator", "-"));
    return shard.apply(ts.apply(out));
  }

  @Test
  @SuppressWarnings("unchecked")
  void 체인_service_a_image_load_만_버리고_나머지는_index_로_간다() {
    String ts = "\"@timestamp\":\"2026-11-12T23:59:59.123456789Z\"";
    SinkRecord dropped = chain(case2(), "logstash8",
        record(json("{" + ts + ",\"app\":{\"version_code\":10269},\"name\":\"image_load::start\"}")));
    assertNull(dropped);

    SinkRecord kept = chain(case2(), "logstash8",
        record(json("{" + ts + ",\"app\":{\"version_code\":10270},\"name\":\"image_load::start\"}")));
    assertNotNull(kept);
    assertEquals("service-a-20261112", kept.topic());
    Map<String, Object> v = (Map<String, Object>) kept.value();
    assertEquals("2026-11-12T23:59:59.123456789Z", v.get("@timestamp"));
    assertEquals(Map.of("version_code", 10270L), v.get("app"));
    assertEquals("image_load::start", v.get("name"));
  }

  @Test
  @SuppressWarnings("unchecked")
  void 체인_pod_name_없는_것만_버린다() {
    assertNull(chain(case1(), "millis", record(json("{\"@timestamp\":\"2026-11-12T10:00:00.5Z\",\"message\":\"m\"}"))));
    SinkRecord kept = chain(case1(), "millis",
        record(json("{\"@timestamp\":\"2026-11-12T10:00:00.5Z\",\"message\":\"m\",\"pod_name\":\"p-1\"}")));
    assertNotNull(kept);
    assertEquals("service-a-20261112", kept.topic());
    assertEquals("2026-11-12T10:00:00.500Z", ((Map<String, Object>) kept.value()).get("@timestamp"));
    // @timestamp 가 없으면 LogstashTimestamp 가 레코드 시각을 넣는다 — 버리는 판정과 무관
    SinkRecord noTs = chain(case1(), "millis", record(json("{\"pod_name\":\"p-1\"}")));
    assertEquals("service-a-20261112", noTs.topic());
  }

  @Test
  void 체인_tombstone_은_Filter_를_지나간다() {
    Filter<SinkRecord> filter = new Filter<>();
    filter.configure(Map.of());
    SinkRecord tombstone = record(null);
    assertFalse(case1().test(tombstone)); // Filter 가 적용되지 않는다 → 뒤 단계로 그대로 간다
  }

  // ── 결정론 ────────────────────────────────────────────────────────────────

  /** 판정에 시계·난수가 끼어들지 않는다. 상수 풀에 그런 참조가 없는지 본다(내부 클래스 포함). */
  @Test
  void 시계와_난수를_읽는_코드가_없다() throws IOException {
    List<String> utf8 = new ArrayList<>();
    for (String name : new String[] {"FieldCondition", "FieldCondition$Condition", "FieldCondition$Op",
        "FieldCondition$ValueType"}) {
      utf8.addAll(constantPoolUtf8(name));
    }
    assertTrue(utf8.contains("truthy"), "상수 풀 파싱이 동작해야 한다");
    for (String banned : new String[] {"currentTimeMillis", "nanoTime", "now", "java/time/Clock", "java/time/Instant",
        "java/util/Random", "java/util/concurrent/ThreadLocalRandom", "java/util/UUID", "java/lang/Math"}) {
      assertFalse(utf8.contains(banned), "비결정 요소 참조 발견: " + banned);
    }
  }

  /** JVMS §4.4 상수 풀에서 CONSTANT_Utf8 항목만 꺼낸다. */
  private static List<String> constantPoolUtf8(String simpleName) throws IOException {
    try (InputStream in = FieldCondition.class.getResourceAsStream(simpleName + ".class")) {
      assertNotNull(in, simpleName);
      DataInputStream d = new DataInputStream(in);
      d.readInt();           // magic
      d.readUnsignedShort(); // minor
      d.readUnsignedShort(); // major
      int count = d.readUnsignedShort();
      List<String> out = new ArrayList<>();
      for (int i = 1; i < count; i++) {
        int tag = d.readUnsignedByte();
        switch (tag) {
          case 1 -> out.add(d.readUTF());
          case 7, 8, 16, 19, 20 -> d.skipBytes(2);
          case 15 -> d.skipBytes(3);
          case 3, 4, 9, 10, 11, 12, 17, 18 -> d.skipBytes(4);
          case 5, 6 -> {
            d.skipBytes(8);
            i++;
          }
          default -> throw new IOException("알 수 없는 상수 풀 태그: " + tag);
        }
      }
      return out;
    }
  }
}
