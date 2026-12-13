package com.example.kafka.connect.smt;

import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.transforms.Filter;
import org.apache.kafka.connect.transforms.InsertField;
import org.apache.kafka.connect.transforms.ReplaceField;
import org.apache.kafka.connect.transforms.Transformation;
import org.apache.kafka.connect.transforms.predicates.Predicate;
import org.junit.jupiter.api.Test;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;

/**
 * 원래 커넥터 체인 앞에 {@code DlqReplay} 하나만 더하면 DLQ 레코드가 원래 커넥터가 만들었을 index·문서 ID·값으로 나오는지 본다.
 * 체인은 pilot values(k8s-manifests develop, kafka-connect-pilot-values.yaml, 2026-11-23 읽음) 그대로다.
 * <ul>
 *   <li>{@code app_log-es}: {@code notToday,drop,ts,ver,shard} — blocks 없음</li>
 *   <li>{@code svcadm_prd_admin_api_application-es}: {@code ts,hashEnable,paramsEnable,ver,shard} — blocks {@code prd:1,stg:2}, size 1000</li>
 * </ul>
 */
class DlqReplayChainTest {

  /** Connect 3.9.1 {@code TransformationStage.apply}: {@code predicate == null || negate ^ predicate.test(r)} 일 때만 적용. */
  private record Stage(Predicate<SinkRecord> predicate, Transformation<SinkRecord> t) {
    SinkRecord apply(SinkRecord r) {
      return predicate == null || predicate.test(r) ? t.apply(r) : r;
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

  private static <T extends Transformation<SinkRecord>> T t(T plugin, Map<String, String> cfg) {
    plugin.configure(cfg);
    return plugin;
  }

  private static Stage replay(String connector) {
    return new Stage(null, t(new DlqReplay<>(), Map.of("origin.connector", connector)));
  }

  private static List<Stage> withReplay(String connector, List<Stage> chain) {
    List<Stage> out = new ArrayList<>();
    out.add(replay(connector));
    out.addAll(chain);
    return out;
  }

  private static Stage shard(String prefix, Map<String, String> extra) {
    Map<String, String> cfg = new java.util.HashMap<>(Map.of("table.prefix", prefix, "separator", "-",
        "date.format", "yyyyMMdd", "date.field", "@timestamp", "timezone", "UTC"));
    cfg.putAll(extra);
    return new Stage(null, t(new DateShardedTopic<>(), cfg));
  }

  /** values 의 app_log-es transforms 그대로. */
  private static List<Stage> css() {
    TimestampNotToday<SinkRecord> notTodayKst = new TimestampNotToday<>();
    notTodayKst.configure(Map.of("max.past.days", "1", "window.timezone", "UTC"));
    return List.of(
        new Stage(notTodayKst, t(new Filter<>(), Map.of())),
        new Stage(null, t(new ReplaceField.Value<>(), Map.of("exclude",
            "backtrace,insertId,labels,remote_ip,req_headers,req_remote_ip,req_path,req_method,logName,server_node,"
                + "x_forwarded_for,source_type"))),
        new Stage(null, t(new LogstashTimestamp.Value<>(), Map.of("precision", "logstash8"))),
        new Stage(null, t(new InsertField.Value<>(), Map.of("static.field", "@version", "static.value", "1"))),
        shard("test_css_logic_application", Map.of()));
  }

  /** values 의 svcadm_prd_admin_api_application-es transforms 그대로(blocks 커넥터). */
  private static List<Stage> svc_admin() {
    return List.of(
        new Stage(null, t(new LogstashTimestamp.Value<>(), Map.of("precision", "millis"))),
        new Stage(null, t(new FieldDefault.Value<>(),
            Map.of("field", "trace.additional_infos.hash.enable", "convert", "boolean"))),
        new Stage(null, t(new FieldDefault.Value<>(), Map.of("field", "trace.params.enable", "convert", "boolean"))),
        new Stage(null, t(new InsertField.Value<>(), Map.of("static.field", "@version", "static.value", "1"))),
        shard("test_svcadm_prd_admin_api_application", Map.of("partition.block.size", "1000",
            "partition.blocks", "svcadm_prd_admin_api_application:1,svcadm_stg_admin_api_application:2")));
  }

  private static final String CSS = "app_log-es";
  private static final String svc_admin = "svcadm_prd_admin_api_application-es";

  // 2026-11-23T00:10:00.500Z. 11-23 time 거부 사고 시각대의 레코드
  private static final long TS_1123 = 1795392600500L;
  private static final String CSS_VALUE = "{\"@timestamp\":\"2026-11-23T00:10:00.123456Z\",\"severity\":\"WARN\","
      + "\"remote_ip\":\"10.0.0.1\",\"trace\":{\"params\":{\"content_type\":\"json\"},"
      + "\"additional_infos\":{\"time\":\"2026-11-23 09:10:00 +0900\"}},\"message\":\"m\"}";

  private static SinkRecord dlqOf(String connector, SinkRecord orig, String dlqTopic, long dlqOffset, String value) {
    return Dlq.fromDlq(orig, dlqTopic, dlqOffset, Dlq.simple(),
        Dlq.reporterHeaders(connector, orig.topic(), orig.kafkaPartition(), orig.kafkaOffset()), value);
  }

  @Test
  void css_재처리_결과가_원래_커넥터_결과와_같다() {
    SinkRecord orig = Dlq.original("app_log", 0, 3878100872L, TS_1123, CSS_VALUE);
    SinkRecord expected = run(css(), orig);
    assertNotNull(expected);
    assertEquals("test_css_logic_application-20261123+0+3878100872", Dlq.docId(expected));

    SinkRecord replayed = run(withReplay(CSS, css()), dlqOf(CSS, orig, "dlq-app_log-es", 4321, CSS_VALUE));
    assertNotNull(replayed);
    assertEquals(Dlq.docId(expected), Dlq.docId(replayed));
    assertEquals(expected.value(), replayed.value()); // ReplaceField·LogstashTimestamp·@version 결과까지 같다
  }

  @Test
  void css_같은_원본이_DLQ_에_여러_번_있어도_ID_는_하나() {
    SinkRecord orig = Dlq.original("app_log", 0, 3878100872L, TS_1123, CSS_VALUE);
    List<String> ids = new ArrayList<>();
    for (long dlqOffset : new long[] {4321, 4322, 5000, 5001, 5002, 5003}) { // 로컬 실측 E3e: 1건이 6행
      ids.add(Dlq.docId(run(withReplay(CSS, css()), dlqOf(CSS, orig, "dlq-app_log-es", dlqOffset, CSS_VALUE))));
    }
    assertEquals(1, ids.stream().distinct().count(), ids.toString());
  }

  @Test
  void DlqReplay_없이_읽으면_DLQ_오프셋_ID_가_된다() {
    // 2026-11-23 재처리 시험에서 본 결과: _id = <index>+0+<DLQ 오프셋>
    SinkRecord orig = Dlq.original("app_log", 0, 3878100872L, TS_1123, CSS_VALUE);
    SinkRecord a = run(css(), dlqOf(CSS, orig, "dlq-app_log-es", 4321, CSS_VALUE));
    SinkRecord b = run(css(), dlqOf(CSS, orig, "dlq-app_log-es", 4322, CSS_VALUE));
    assertEquals("test_css_logic_application-20261123+0+4321", Dlq.docId(a));
    assertNotEquals(Dlq.docId(a), Dlq.docId(b)); // 같은 원본이 문서 두 개가 된다
  }

  @Test
  void 오래된_레코드도_재처리에서_날짜_필터를_통과한다() {
    // TimestampNotToday 는 현재 시각이 아니라 레코드 시각과 비교한다. DLQ 레코드의 시각은 원본 시각 그대로다.
    // 원래 커넥터에서 통과한(그래서 TASK_PUT 까지 간) 레코드는 며칠 뒤 재처리해도 통과한다.
    SinkRecord orig = Dlq.original("app_log", 0, 1L, TS_1123, CSS_VALUE);
    assertNotNull(run(withReplay(CSS, css()), dlqOf(CSS, orig, "dlq-app_log-es", 1, CSS_VALUE)));
    // 원래 커넥터가 버렸을 레코드(이벤트 날짜가 레코드 날짜보다 2일 전)는 재처리에서도 버린다 — 판정이 같다
    String old = CSS_VALUE.replace("2026-11-23T00:10:00.123456Z", "2026-11-21T00:10:00Z");
    SinkRecord o2 = Dlq.original("app_log", 0, 2L, TS_1123, old);
    assertNull(run(css(), o2));
    assertNull(run(withReplay(CSS, css()), dlqOf(CSS, o2, "dlq-app_log-es", 2, old)));
  }

  @Test
  void blocks_커넥터_재처리_ID_가_원래와_같다() {
    String v = "{\"@timestamp\":\"2026-11-22T06:55:00.000Z\",\"trace\":{\"additional_infos\":{\"hash\":{\"enable\":1}},"
        + "\"params\":{\"publisher\":{\"reward_ratio\":\"x\"}}}}";
    for (String[] tp : new String[][] {{"svcadm_prd_admin_api_application", "1000"}, {"svcadm_stg_admin_api_application", "2000"}}) {
      SinkRecord orig = Dlq.original(tp[0], 0, 777L, 1795330500000L, v);
      SinkRecord expected = run(svc_admin(), orig);
      assertEquals("test_svcadm_prd_admin_api_application-20261122+" + tp[1] + "+777", Dlq.docId(expected));
      SinkRecord replayed = run(withReplay(svc_admin, svc_admin()), dlqOf(svc_admin, orig, "dlq-svcadm_prd_admin_api_application-es", 0, v));
      assertEquals(Dlq.docId(expected), Dlq.docId(replayed));
      assertEquals(expected.value(), replayed.value());
    }
  }

  @Test
  void blocks_커넥터는_DlqReplay_없이_DLQ_를_읽으면_죽는다() {
    String v = "{\"@timestamp\":\"2026-11-22T06:55:00.000Z\"}";
    SinkRecord orig = Dlq.original("svcadm_prd_admin_api_application", 0, 777L, 1795330500000L, v);
    SinkRecord dlq = dlqOf(svc_admin, orig, "dlq-svcadm_prd_admin_api_application-es", 0, v);
    DataException e = assertThrows(DataException.class, () -> run(svc_admin(), dlq));
    assertEquals(true, e.getMessage().contains("partition.blocks"), e.getMessage());
  }
}
