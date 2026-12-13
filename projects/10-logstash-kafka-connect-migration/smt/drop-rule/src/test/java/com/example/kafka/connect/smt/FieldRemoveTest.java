package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.sink.SinkRecord;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.slf4j.MDC;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static com.example.kafka.connect.smt.Records.json;
import static com.example.kafka.connect.smt.Records.record;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class FieldRemoveTest {

  private LogCapture logs;

  @BeforeEach
  void setUp() {
    logs = new LogCapture();
    MDC.put(DropLog.MDC_CONNECTOR_CONTEXT, "[app_log-es|task-0] ");
  }

  @AfterEach
  void tearDown() {
    logs.close();
    MDC.clear();
  }

  /** 드랍마다 로그(log.interval.ms=0). */
  private static FieldRemove<SinkRecord> rm(String fields) {
    FieldRemove<SinkRecord> t = new FieldRemove.Value<>();
    t.configure(Map.of("fields", fields, "rule.name", "r", "log.interval.ms", "0"));
    return t;
  }

  @SuppressWarnings("unchecked")
  private static Map<String, Object> apply(FieldRemove<SinkRecord> t, String json) {
    return (Map<String, Object>) t.apply(record(json(json))).value();
  }

  @Test
  void 한_경로를_지우고_다른_키와_순서는_그대로() {
    Map<String, Object> v = json(
        "{\"z\":1,\"trace\":{\"a\":0,\"params\":{\"x\":1,\"push\":true,\"y\":2},\"b\":3},\"a\":2}");
    @SuppressWarnings("unchecked")
    Map<String, Object> out = (Map<String, Object>) rm("trace.params.push").apply(record(v)).value();
    assertEquals(json("{\"z\":1,\"trace\":{\"a\":0,\"params\":{\"x\":1,\"y\":2},\"b\":3},\"a\":2}"), out);
    // 키 순서는 원본 Map 의 순회 순서 그대로(JsonConverter 는 HashMap 이라 입력 문자열 순서와는 다르다)
    assertEquals(new ArrayList<>(v.keySet()), new ArrayList<>(out.keySet()));
    @SuppressWarnings("unchecked")
    var inParams = new ArrayList<>(((Map<String, Object>) ((Map<String, Object>) v.get("trace")).get("params")).keySet());
    inParams.remove("push");
    @SuppressWarnings("unchecked")
    var params = (Map<String, Object>) ((Map<String, Object>) out.get("trace")).get("params");
    assertEquals(inParams, new ArrayList<>(params.keySet()));
    assertEquals(List.of("org-drop kind=field rule=r connector=app_log-es task=0 topic=app_log partition=3"
        + " count=1 offset.min=42 offset.max=42 paths=trace.params.push"), logs.messages());
  }

  @Test
  void 여러_경로_있는_것만_지우고_지운_것만_로그에() {
    var t = rm("trace.params.push, trace.additional_infos.error ,trace.params.token,top");
    var out = apply(t, "{\"top\":\"t\",\"trace\":{\"params\":{\"push\":true,\"content_type\":1},"
        + "\"additional_infos\":{\"error\":\"e\",\"k\":1}}}");
    assertEquals(json("{\"trace\":{\"params\":{\"content_type\":1},\"additional_infos\":{\"k\":1}}}"), out);
    assertTrue(logs.messages().get(0).endsWith(" paths=trace.params.push,trace.additional_infos.error,top"),
        logs.messages().get(0));
  }

  @Test
  void 값이_무엇이든_키가_있으면_지운다_null_포함() {
    for (String v : List.of("true", "false", "null", "0", "1.5", "\"s\"", "{}", "{\"m\":1}", "[]", "[1]")) {
      var out = apply(rm("a.b"), "{\"a\":{\"b\":" + v + ",\"c\":1}}");
      assertEquals(json("{\"a\":{\"c\":1}}"), out, v);
    }
  }

  @Test
  void 경로가_없거나_중간이_Map_이_아니면_그대로_같은_레코드_로그_없음() {
    var t = rm("a.b.c");
    for (String in : List.of("{}", "{\"a\":1}", "{\"a\":null}", "{\"a\":\"s\"}", "{\"a\":[{\"b\":{\"c\":1}}]}",
        "{\"a\":{}}", "{\"a\":{\"b\":true}}", "{\"a\":{\"b\":null}}", "{\"a\":{\"b\":{}}}", "{\"a\":{\"b\":{\"d\":1}}}")) {
      SinkRecord r = record(json(in));
      assertSame(r, t.apply(r), in);
    }
    assertTrue(logs.messages().isEmpty());
  }

  @Test
  void 부모가_비어도_남긴다() {
    assertEquals(json("{\"trace\":{\"params\":{}},\"k\":1}"),
        apply(rm("trace.params.push"), "{\"trace\":{\"params\":{\"push\":true}},\"k\":1}"));
    assertEquals(json("{}"), apply(rm("push"), "{\"push\":true}"));
  }

  @Test
  void 같은_부모_아래_두_경로와_겹치는_경로() {
    assertEquals(json("{\"a\":{\"z\":3}}"), apply(rm("a.x,a.y"), "{\"a\":{\"x\":1,\"y\":2,\"z\":3}}"));
    logs.clear();
    // a.b 를 지운 뒤 a.b.c 는 없다 → 로그 paths 에 a.b 만
    assertEquals(json("{\"a\":{}}"), apply(rm("a.b,a.b.c"), "{\"a\":{\"b\":{\"c\":1}}}"));
    assertTrue(logs.messages().get(0).endsWith(" paths=a.b"), logs.messages().get(0));
    logs.clear();
    // 순서를 바꾸면 a.b.c 를 지운 뒤 a.b 도 지운다
    assertEquals(json("{\"a\":{}}"), apply(rm("a.b.c,a.b"), "{\"a\":{\"b\":{\"c\":1}}}"));
    assertTrue(logs.messages().get(0).endsWith(" paths=a.b.c,a.b"), logs.messages().get(0));
  }

  @Test
  void 원본_Map_을_바꾸지_않는다() {
    Map<String, Object> v = json("{\"trace\":{\"params\":{\"push\":true,\"x\":1},\"o\":{\"k\":1}},\"l\":[1]}");
    Map<String, Object> before = json("{\"trace\":{\"params\":{\"push\":true,\"x\":1},\"o\":{\"k\":1}},\"l\":[1]}");
    SinkRecord r = record(v);
    var out = rm("trace.params.push,trace.params.x").apply(r);
    assertEquals(before, v);
    assertEquals(before, r.value());
    assertEquals(json("{\"trace\":{\"params\":{},\"o\":{\"k\":1}},\"l\":[1]}"), out.value());
  }

  @Test
  void 멱등이고_레코드의_나머지는_그대로() {
    var t = rm("trace.params.push");
    SinkRecord r = record(json("{\"trace\":{\"params\":{\"push\":true}}}"));
    SinkRecord once = t.apply(r);
    SinkRecord twice = t.apply(once);
    assertSame(once, twice); // 두 번째는 지울 것이 없다
    assertEquals(r.topic(), once.topic());
    assertEquals(r.kafkaPartition(), once.kafkaPartition());
    assertEquals(r.kafkaOffset(), once.kafkaOffset());
    assertEquals(r.timestamp(), once.timestamp());
    assertEquals(1, logs.events.size());
  }

  @Test
  void tombstone_과_Map_이_아닌_값은_통과() {
    var t = rm("a");
    for (Object v : Arrays.asList(null, "a", List.of(Map.of("a", 1)), 1L)) {
      SinkRecord r = record(v);
      assertSame(r, t.apply(r));
    }
    assertTrue(logs.messages().isEmpty());
  }

  @Test
  void Struct_는_예외() {
    Schema s = SchemaBuilder.struct().field("a", Schema.OPTIONAL_STRING_SCHEMA).build();
    assertThrows(DataException.class, () -> rm("a").apply(record(new Struct(s).put("a", "x"))));
  }

  private static void bad(String... kv) {
    Map<String, String> cfg = new HashMap<>();
    for (int i = 0; i < kv.length; i += 2) {
      cfg.put(kv[i], kv[i + 1]);
    }
    assertThrows(ConfigException.class, () -> new FieldRemove.Value<SinkRecord>().configure(cfg), cfg.toString());
  }

  @Test
  void 잘못된_설정은_ConfigException() {
    bad("rule.name", "r");                                  // fields 없음
    bad("fields", "", "rule.name", "r");
    bad("fields", "a,,b", "rule.name", "r");
    bad("fields", "a..b", "rule.name", "r");
    bad("fields", ".a", "rule.name", "r");
    bad("fields", "a.", "rule.name", "r");
    bad("fields", "a,a", "rule.name", "r");
    bad("fields", "a");                                     // rule.name 없음
    bad("fields", "a", "rule.name", "규칙");
    bad("fields", "a", "rule.name", "r", "log.interval.ms", "-5");
  }

  @Test
  void config_와_toString() {
    var t = rm("a.b,c");
    assertTrue(t.config().configKeys().containsKey("fields"));
    assertTrue(t.config().configKeys().containsKey("rule.name"));
    assertTrue(t.config().configKeys().containsKey("log.interval.ms"));
    assertEquals("FieldRemove{fields=[a.b, c], rule=r}", t.toString());
    t.close();
  }
}
