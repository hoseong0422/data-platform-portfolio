package com.example.kafka.connect.smt;

import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.transforms.Filter;
import org.apache.kafka.connect.transforms.InsertField;
import org.apache.kafka.connect.transforms.ReplaceField;
import org.apache.kafka.connect.transforms.Transformation;
import org.apache.kafka.connect.transforms.predicates.Predicate;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.slf4j.MDC;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import static com.example.kafka.connect.smt.Records.json;
import static com.example.kafka.connect.smt.Records.record;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * pilot {@code app_log-es} 의 현재 체인(k8s-manifests develop, kafka-connect-pilot-values.yaml, 2026-11-19 읽음)
 * {@code notToday,drop,ts,ver,shard} 앞·뒤에 드랍 규칙을 넣는다.
 * <ul>
 *   <li>(a) 이벤트 드랍: {@code RecordDrop}(또는 표준 {@code Filter}) + {@code FieldCondition op=type value=boolean}</li>
 *   <li>(b) 필드 드랍: {@code FieldRemove$Value fields=trace.params.push} + 같은 predicate</li>
 * </ul>
 * push 가 boolean 이면 (a) 버려지고 (b) push 만 빠진다. push 가 object 이거나 없으면 둘 다 기존 체인 결과와 같다.
 */
class AppLogChainTest {

  /** Connect 3.9.1 {@code TransformationStage.apply}: {@code predicate == null || negate ^ predicate.test(r)} 일 때만 적용. */
  private record Stage(Predicate<SinkRecord> predicate, boolean negate, Transformation<SinkRecord> t) {
    SinkRecord apply(SinkRecord r) {
      return predicate == null || negate ^ predicate.test(r) ? t.apply(r) : r;
    }
  }

  private static SinkRecord run(List<Stage> chain, SinkRecord r) {
    for (Stage s : chain) {
      r = s.apply(r);
      if (r == null) {
        return null;
      }
    }
    return r;
  }

  private static <T> T configured(T plugin, Map<String, String> cfg) {
    if (plugin instanceof Transformation<?> t) {
      t.configure(cfg);
    } else {
      ((Predicate<?>) plugin).configure(cfg);
    }
    return plugin;
  }

  /** values 의 app_log-es transforms 그대로. */
  private static List<Stage> current() {
    TimestampNotToday<SinkRecord> notTodayKst = configured(new TimestampNotToday<>(),
        Map.of("max.past.days", "1", "window.timezone", "UTC"));
    return new ArrayList<>(List.of(
        new Stage(notTodayKst, false, configured(new Filter<>(), Map.of())),
        new Stage(null, false, configured(new ReplaceField.Value<>(), Map.of("exclude",
            "backtrace,insertId,labels,remote_ip,req_headers,req_remote_ip,req_path,req_method,logName,server_node,"
                + "x_forwarded_for,source_type"))),
        new Stage(null, false, configured(new LogstashTimestamp.Value<>(), Map.of("precision", "logstash8"))),
        new Stage(null, false, configured(new InsertField.Value<>(),
            Map.of("static.field", "@version", "static.value", "1"))),
        new Stage(null, false, configured(new DateShardedTopic<>(), Map.of(
            "table.prefix", "test_css_logic_application", "separator", "-", "date.format", "yyyyMMdd",
            "date.field", "@timestamp", "timezone", "UTC")))));
  }

  private static FieldCondition<SinkRecord> pushIsBoolean() {
    return configured(new FieldCondition<>(), Map.of(
        "conditions", "push",
        "conditions.push.field", "trace.params.push",
        "conditions.push.op", "type",
        "conditions.push.value", "boolean"));
  }

  private static Stage recordDrop() {
    return new Stage(pushIsBoolean(), false,
        configured(new RecordDrop<>(), Map.of("rule.name", "app_log-push-boolean", "log.interval.ms", "0")));
  }

  private static Stage filter() {
    return new Stage(pushIsBoolean(), false, configured(new Filter<>(), Map.of()));
  }

  private static Stage fieldRemove() {
    return new Stage(pushIsBoolean(), false, configured(new FieldRemove.Value<>(), Map.of(
        "fields", "trace.params.push", "rule.name", "app_log-push-boolean", "log.interval.ms", "0")));
  }

  private static List<Stage> front(Stage s) {
    List<Stage> c = current();
    c.add(0, s);
    return c;
  }

  private static List<Stage> back(Stage s) {
    List<Stage> c = current();
    c.add(s);
    return c;
  }

  private static final String BASE = "\"@timestamp\":\"2026-11-19T03:00:00.123456Z\",\"name\":\"launch\","
      + "\"remote_ip\":\"10.0.0.1\",\"backtrace\":\"bt\",\"user_id\":7";

  private static String withParams(String params) {
    return "{" + BASE + ",\"trace\":{\"action\":\"open\",\"params\":" + params + "}}";
  }

  private static final String PUSH_TRUE = withParams("{\"push\":true,\"screen\":\"home\"}");
  private static final String PUSH_FALSE = withParams("{\"push\":false,\"screen\":\"home\"}");
  private static final String PUSH_OBJECT = withParams(
      "{\"push\":{\"landing_url\":\"https://example.invalid/x\",\"message\":\"m\",\"push_key\":\"k\"},\"screen\":\"home\"}");
  private static final String NO_PUSH = withParams("{\"screen\":\"home\"}");
  private static final String NO_TRACE = "{" + BASE + "}";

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

  private static SinkRecord in(String json) {
    return record(json(json), 5, 1000L);
  }

  private static void assertSameOutput(SinkRecord expected, SinkRecord actual) {
    assertNotNull(expected);
    assertNotNull(actual);
    assertEquals(expected.topic(), actual.topic());
    assertEquals(expected.value(), actual.value());
    assertEquals(expected.timestamp(), actual.timestamp());
  }

  @Test
  void 기존_체인_결과() {
    SinkRecord out = run(current(), in(PUSH_TRUE));
    assertEquals("test_css_logic_application-20261119", out.topic());
    @SuppressWarnings("unchecked")
    Map<String, Object> v = (Map<String, Object>) out.value();
    assertEquals("1", v.get("@version"));
    assertTrue(!v.containsKey("remote_ip") && !v.containsKey("backtrace"));
    assertEquals(json("{\"action\":\"open\",\"params\":{\"push\":true,\"screen\":\"home\"}}"), v.get("trace"));
  }

  @Test
  void a_이벤트_드랍_push_boolean_만_버린다_RecordDrop_과_Filter() {
    for (Stage s : List.of(recordDrop(), filter())) {
      assertNull(run(front(s), in(PUSH_TRUE)));
      assertNull(run(front(s), in(PUSH_FALSE)));
      for (String keep : List.of(PUSH_OBJECT, NO_PUSH, NO_TRACE)) {
        assertSameOutput(run(current(), in(keep)), run(front(s), in(keep)));
      }
    }
    // 로그는 RecordDrop 이 버린 2건만(표준 Filter 는 남기지 않는다)
    assertEquals(List.of(
        "org-drop kind=record rule=app_log-push-boolean connector=app_log-es task=0 topic=app_log"
            + " partition=5 count=1 offset.min=1000 offset.max=1000 paths=-",
        "org-drop kind=record rule=app_log-push-boolean connector=app_log-es task=0 topic=app_log"
            + " partition=5 count=1 offset.min=1000 offset.max=1000 paths=-"),
        logs.messages());
  }

  @Test
  void b_필드_드랍_push_boolean_이면_push_만_빠진다_앞이든_뒤든() {
    for (List<Stage> chain : List.of(front(fieldRemove()), back(fieldRemove()))) {
      SinkRecord out = run(chain, in(PUSH_TRUE));
      assertSameOutput(run(current(), in(NO_PUSH)), out); // push 만 없는 레코드와 같다
      assertSameOutput(run(current(), in(NO_PUSH)), run(chain, in(PUSH_FALSE)));
      for (String keep : List.of(PUSH_OBJECT, NO_PUSH, NO_TRACE)) {
        assertSameOutput(run(current(), in(keep)), run(chain, in(keep)));
      }
    }
    // 앞 2건 + 뒤 2건. 뒤에 두어도 토픽은 원본(app_log) — DateShardedTopic 이 바꾼 이름이 아니다
    assertEquals(4, logs.events.size());
    for (String m : logs.messages()) {
      assertEquals("org-drop kind=field rule=app_log-push-boolean connector=app_log-es task=0"
          + " topic=app_log partition=5 count=1 offset.min=1000 offset.max=1000 paths=trace.params.push", m);
    }
  }

  @Test
  void KST_당일_필터에_버려지는_레코드는_드랍_로그에_세지_않는다_규칙이_뒤에_있을_때() {
    String old = PUSH_TRUE.replace("2026-11-19T03:00:00.123456Z", "2026-11-10T03:00:00Z");
    assertNull(run(back(fieldRemove()), in(old)));
    assertTrue(logs.events.isEmpty());
    // 앞에 두면 notToday 보다 먼저 지워 센다 — 드랍 로그는 "규칙이 적용된 건수" 이고 최종 적재 여부와는 별개
    assertNull(run(front(fieldRemove()), in(old)));
    assertEquals(1, logs.events.size());
  }

  @Test
  void negate_여도_로그는_실제로_버린_것만() {
    // "push 가 object 가 아니면 버림" — negate 로 뒤집는다. 키가 없으면(type 거짓) negate 로 참이 되어 버려진다.
    FieldCondition<SinkRecord> pushIsObject = configured(new FieldCondition<>(), Map.of(
        "conditions", "push", "conditions.push.field", "trace.params.push",
        "conditions.push.op", "type", "conditions.push.value", "object"));
    Stage s = new Stage(pushIsObject, true,
        configured(new RecordDrop<>(), Map.of("rule.name", "not-object", "log.interval.ms", "0")));
    int dropped = 0;
    for (String json : List.of(PUSH_TRUE, PUSH_OBJECT, NO_PUSH, NO_TRACE, PUSH_FALSE)) {
      if (run(front(s), in(json)) == null) {
        dropped++;
      }
    }
    assertEquals(4, dropped);
    assertEquals(dropped, logs.events.size());
  }
}
