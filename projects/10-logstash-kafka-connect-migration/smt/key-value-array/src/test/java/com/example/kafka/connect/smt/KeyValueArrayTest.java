package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.sink.SinkRecord;
import org.junit.jupiter.api.Test;

import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class KeyValueArrayTest {

  /** 2026-11-10T00:00:39.350Z */
  private static final long FIXED = 1794268839350L;

  private static KeyValueArray<SinkRecord> smt(Map<String, String> cfg) {
    KeyValueArray<SinkRecord> t = new KeyValueArray<>(() -> FIXED);
    t.configure(cfg);
    return t;
  }

  private static SinkRecord record(Object value) {
    return new SinkRecord("feed_applog", 0, null, null, null, value, 0L);
  }

  @SuppressWarnings("unchecked")
  private static Map<String, Object> apply(KeyValueArray<SinkRecord> t, Map<String, Object> value) {
    return (Map<String, Object>) t.apply(record(value)).value();
  }

  private static Map<String, Object> param(String key, String type, Object v) {
    Map<String, Object> typed = new LinkedHashMap<>();
    typed.put(type, v);
    Map<String, Object> p = new LinkedHashMap<>();
    p.put("key", key);
    p.put("value", typed);
    return p;
  }

  @Test
  void convertsEachTypeLikeTheRubyFilter() {
    Map<String, Object> info = new LinkedHashMap<>();
    info.put("slug", "ai_recommend");
    info.put("error_code_i", 204L);
    info.put("ratio", 0.5);
    info.put("loaded_sdk", true);
    info.put("gone", null);

    Map<String, Object> in = new LinkedHashMap<>();
    in.put("info", info);
    in.put("session_id", "t1794237031");

    Map<String, Object> out = apply(smt(Map.of("fields", "info")), in);

    assertEquals(List.of(
        param("slug", "string_value", "ai_recommend"),
        param("error_code_i", "int_value", 204L),
        param("ratio", "float_value", 0.5),
        param("loaded_sdk", "boolean_value", true)), out.get("info"));
    assertEquals("t1794237031", out.get("session_id"));
  }

  @Test
  void nestedMapUsesRubyToSByDefault() {
    Map<String, Object> browser = new LinkedHashMap<>();
    browser.put("name", "Chrome");
    browser.put("version", "156.0.8078.47");
    browser.put("mobile", false);
    browser.put("n", 3L);
    browser.put("x", null);
    Map<String, Object> device = new LinkedHashMap<>();
    device.put("browser", browser);

    Map<String, Object> out = apply(smt(Map.of("fields", "device")), new HashMap<>(Map.of("device", device)));

    assertEquals(List.of(param("browser", "string_value",
            "{\"name\"=>\"Chrome\", \"version\"=>\"156.0.8078.47\", \"mobile\"=>false, \"n\"=>3, \"x\"=>nil}")),
        out.get("device"));
  }

  @Test
  void nestedMapAsJsonWhenConfigured() {
    Map<String, Object> browser = new LinkedHashMap<>();
    browser.put("name", "Chrome");
    browser.put("tags", List.of("a", 1L));
    Map<String, Object> out = apply(
        smt(Map.of("fields", "device", "nested.format", "json")),
        new HashMap<>(Map.of("device", Map.of("browser", browser))));

    assertEquals(List.of(param("browser", "string_value", "{\"name\":\"Chrome\",\"tags\":[\"a\",1]}")),
        out.get("device"));
  }

  @Test
  void leavesNonMapTargetsUntouched() {
    Map<String, Object> in = new LinkedHashMap<>();
    in.put("user", null);
    in.put("app", List.of("already", "array"));
    in.put("info", "text");

    Map<String, Object> out = apply(smt(Map.of("fields", "info,device,user,app")), in);

    assertNull(out.get("user"));
    assertTrue(out.containsKey("user"));
    assertEquals(List.of("already", "array"), out.get("app"));
    assertEquals("text", out.get("info"));
    assertTrue(!out.containsKey("device"));
  }

  @Test
  void emptyMapBecomesEmptyArray() {
    Map<String, Object> out = apply(smt(Map.of("fields", "info")), new HashMap<>(Map.of("info", Map.of())));
    assertEquals(List.of(), out.get("info"));
  }

  @Test
  void addsTimestampFieldsLikeLogstash() {
    Map<String, Object> out = apply(
        smt(Map.of("fields", "info", "timestamp.fields", "@timestamp, consumer_timestamp")),
        new HashMap<>(Map.of("info", Map.of("a", 1L))));
    assertEquals("2026-11-10T00:00:39.350Z", out.get("@timestamp"));
    assertEquals("2026-11-10T00:00:39.350Z", out.get("consumer_timestamp"));
  }

  @Test
  void doesNotMutateInputMap() {
    Map<String, Object> info = new HashMap<>(Map.of("a", 1L));
    Map<String, Object> in = new HashMap<>(Map.of("info", info));
    apply(smt(Map.of("fields", "info")), in);
    assertSame(info, in.get("info"));
  }

  @Test
  void passesThroughTombstoneAndNonMap() {
    KeyValueArray<SinkRecord> t = smt(Map.of("fields", "info"));
    SinkRecord tomb = record(null);
    assertSame(tomb, t.apply(tomb));
    SinkRecord str = record("raw");
    assertSame(str, t.apply(str));
  }

  @Test
  void rejectsEmptyFields() {
    assertThrows(ConfigException.class, () -> smt(Map.of("fields", " ")));
  }

  @Test
  void rubyStringAndFloatFormatting() {
    assertEquals("\"a\\\"b\\\\c\\n\\#{x} #y 한글\"", RubyInspect.toS("a\"b\\c\n#{x} #y 한글"));
    assertEquals("1.0", RubyInspect.rubyFloat(1.0));
    assertEquals("0.5", RubyInspect.rubyFloat(0.5));
    assertEquals("123456.789", RubyInspect.rubyFloat(123456.789));
    assertEquals("1.0e+16", RubyInspect.rubyFloat(1e16));
    assertEquals("1.5e-05", RubyInspect.rubyFloat(0.000015));
    assertEquals("[1, \"a\", nil, true]", RubyInspect.toS(java.util.Arrays.asList(1L, "a", null, true)));
  }
}
