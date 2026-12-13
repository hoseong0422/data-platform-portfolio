package com.example.kafka.connect.smt;

import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.sink.SinkRecord;
import org.junit.jupiter.api.Test;

import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * 값은 전부 samples/logs/*.log 의 실제 레코드에서 가져왔다.
 */
class DateShardedTopicTest {

  private static final long KAFKA_TS = 1757000000000L; // 2025-09-04T16:53:20Z — 필드와 다른 날짜

  private DateShardedTopic<SinkRecord> smt(String... kv) {
    Map<String, String> cfg = new HashMap<>();
    for (int i = 0; i < kv.length; i += 2) {
      cfg.put(kv[i], kv[i + 1]);
    }
    DateShardedTopic<SinkRecord> t = new DateShardedTopic<>();
    t.configure(cfg);
    return t;
  }

  private SinkRecord record(String topic, Object value) {
    return new SinkRecord(
        topic, 0, null, null, null, value, 12345L, KAFKA_TS, TimestampType.CREATE_TIME);
  }

  private Map<String, Object> value(String timestamp) {
    Map<String, Object> m = new LinkedHashMap<>();
    m.put("@timestamp", timestamp);
    m.put("action", "server");
    m.put("reward", 1);
    return m;
  }

  @Test
  void 나노초_Z_형식을_읽고_prefix_로_모은다() {
    // reward_log_stg.log 1행
    var out = smt("table.prefix", "reward_log")
        .apply(record("reward_log_stg", value("2026-09-14T07:33:29.053120914Z")));
    assertEquals("reward_log_20260914", out.topic());
  }

  @Test
  void 서로_다른_토픽이_같은_테이블로_모인다() {
    var t = smt("table.prefix", "reward_log");
    String v = "2026-09-15T06:22:22.589732022Z";
    assertEquals("reward_log_20260915", t.apply(record("svc_prd_reward", value(v))).topic());
    assertEquals("reward_log_20260915", t.apply(record("reward_log_stg", value(v))).topic());
    assertEquals("reward_log_20260915", t.apply(record("reward_log", value(v))).topic());
  }

  @Test
  void prefix_를_비우면_원본_토픽을_쓴다() {
    var out = smt().apply(record("reward_log_stg", value("2026-09-14T07:33:29.053Z")));
    assertEquals("reward_log_stg_20260914", out.topic());
  }

  @Test
  void 오프셋이_붙은_형식도_읽는다() {
    // server_time 형식. 16:33+09:00 == 07:33Z 이므로 UTC 로는 같은 날이다.
    var out = smt("table.prefix", "reward_log", "date.field", "server_time")
        .apply(record("reward_log", Map.of("server_time", "2026-09-14T16:33:20.176+09:00")));
    assertEquals("reward_log_20260914", out.topic());
  }

  @Test
  void UTC_와_KST_는_하루_경계가_다르다() {
    // 2026-09-14T23:30Z == 2026-09-15T08:30 KST
    Map<String, Object> v = value("2026-09-14T23:30:00Z");
    assertEquals("reward_log_20260914",
        smt("table.prefix", "reward_log").apply(record("reward_log", v)).topic());
    assertEquals("reward_log_20260915",
        smt("table.prefix", "reward_log", "timezone", "Asia/Seoul")
            .apply(record("reward_log", v)).topic());
  }

  @Test
  void epoch_millis_숫자도_문자열과_같은_날짜를_준다() {
    // 1789371209053 == 2026-09-14T07:33:29.053Z (reward_log_stg.log 1행과 같은 순간)
    var num = smt("table.prefix", "reward_log", "date.field", "ts")
        .apply(record("reward_log", Map.of("ts", 1789371209053L)));
    var str = smt("table.prefix", "reward_log")
        .apply(record("reward_log", value("2026-09-14T07:33:29.053120914Z")));
    assertEquals("reward_log_20260914", num.topic());
    assertEquals(str.topic(), num.topic());
  }

  @Test
  void 필드가_없으면_카프카_레코드_시각으로_폴백한다() {
    var out = smt("table.prefix", "reward_log")
        .apply(record("reward_log", Map.of("action", "server")));
    assertEquals("reward_log_20250904", out.topic()); // KAFKA_TS 기준
  }

  @Test
  void 폴백을_끄면_예외가_난다() {
    var t = smt("table.prefix", "reward_log", "on.missing", "fail");
    assertThrows(DataException.class, () -> t.apply(record("reward_log", Map.of("action", "x"))));
  }

  @Test
  void 파싱_불가한_문자열도_폴백한다() {
    var out = smt("table.prefix", "reward_log").apply(record("reward_log", value("not-a-time")));
    assertEquals("reward_log_20250904", out.topic());
  }

  @Test
  void Struct_에_선언되지_않은_필드여도_죽지_않는다() {
    Schema s = SchemaBuilder.struct().field("action", Schema.OPTIONAL_STRING_SCHEMA).build();
    Struct struct = new Struct(s).put("action", "server");
    var out = smt("table.prefix", "reward_log").apply(record("reward_log", struct));
    assertEquals("reward_log_20250904", out.topic()); // 폴백
  }

  @Test
  void 같은_입력은_항상_같은_토픽을_준다() {
    var t = smt("table.prefix", "reward_log");
    var v = value("2026-09-14T07:33:29.053120914Z");
    assertEquals(
        t.apply(record("reward_log_stg", v)).topic(),
        t.apply(record("reward_log_stg", v)).topic());
  }

  @Test
  void 값과_파티션과_오프셋은_보존된다() {
    var in = record("reward_log_stg", value("2026-09-14T07:33:29.053Z"));
    var out = smt("table.prefix", "reward_log").apply(in);
    assertEquals(in.value(), out.value());
    assertEquals(in.kafkaPartition(), out.kafkaPartition());
    assertEquals(in.kafkaOffset(), out.kafkaOffset());
    assertEquals(in.timestamp(), out.timestamp());
    assertNull(out.valueSchema());
  }

  // ── partition.blocks ──────────────────────────────────────────────────────

  private SinkRecord at(String topic, int partition, long offset) {
    return new SinkRecord(topic, partition, null, null, null,
        value("2026-09-16T01:20:00Z"), offset, KAFKA_TS, TimestampType.CREATE_TIME);
  }

  private static String insertId(SinkRecord r) {
    // SinkRecordConverter.getRowId 와 동일한 식
    return String.format("%s-%d-%d", r.topic(), r.kafkaPartition(), r.kafkaOffset());
  }

  @Test
  void 블록이_없으면_파티션을_건드리지_않는다() {
    var out = smt("table.prefix", "reward_log").apply(at("reward_log_stg", 2, 720));
    assertEquals(2, out.kafkaPartition());
  }

  @Test
  void 블록을_주면_원본_토픽별로_파티션이_갈라진다() {
    var t = smt("table.prefix", "reward_log",
        "partition.blocks", "reward_log:0,svc_prd_reward:1,reward_log_stg:2");
    assertEquals(0,    t.apply(at("reward_log",     0, 720)).kafkaPartition());
    assertEquals(1000, t.apply(at("svc_prd_reward", 0, 720)).kafkaPartition());
    assertEquals(2002, t.apply(at("reward_log_stg", 2, 720)).kafkaPartition());
  }

  @Test
  void 같은_파티션_같은_오프셋이어도_insertId_가_전부_다르다() {
    // 어제 실제 BigQuery 에서 한 행이 조용히 사라진 그 조합.
    var t = smt("table.prefix", "reward_log",
        "partition.blocks", "reward_log:0,svc_prd_reward:1,reward_log_stg:2");
    var ids = new java.util.HashSet<String>();
    for (String topic : new String[] {"reward_log", "svc_prd_reward", "reward_log_stg"}) {
      var out = t.apply(at(topic, 0, 720));
      assertEquals("reward_log_20260916", out.topic()); // 테이블은 여전히 하나
      ids.add(insertId(out));
    }
    assertEquals(3, ids.size(), "insertId 가 겹치면 BigQuery 가 행을 버린다: " + ids);
    assertTrue(ids.contains("reward_log_20260916-0-720"));
    assertTrue(ids.contains("reward_log_20260916-1000-720"));
    assertTrue(ids.contains("reward_log_20260916-2000-720"));
  }

  @Test
  void 블록_없이_합치면_insertId_가_겹친다는_것을_고정한다() {
    // 회귀 방지용 대조군 — 이 테스트가 깨지면 위 테스트의 전제가 바뀐 것이다.
    var t = smt("table.prefix", "reward_log");
    assertEquals(insertId(t.apply(at("svc_prd_reward", 0, 720))),
                 insertId(t.apply(at("reward_log_stg", 0, 720))));
  }

  @Test
  void 오프셋은_바뀌지_않는다() {
    var out = smt("table.prefix", "reward_log", "partition.blocks", "reward_log_stg:2")
        .apply(at("reward_log_stg", 1, 720));
    assertEquals(720L, out.kafkaOffset());
    assertEquals(2001, out.kafkaPartition());
  }

  @Test
  void 블록을_줬는데_목록에_없는_토픽이_오면_죽는다() {
    var t = smt("table.prefix", "reward_log", "partition.blocks", "svc_prd_reward:1");
    assertThrows(DataException.class, () -> t.apply(at("reward_log_stg", 0, 720)));
  }

  @Test
  void 블록_설정_오류는_configure_에서_잡힌다() {
    org.apache.kafka.common.config.ConfigException e;
    e = assertThrows(org.apache.kafka.common.config.ConfigException.class,
        () -> smt("partition.blocks", "reward_log:0,svc_prd_reward:0"));      // 시작값 중복
    assertTrue(e.getMessage().contains("같은 블록 번호"));
    assertThrows(org.apache.kafka.common.config.ConfigException.class,
        () -> smt("partition.blocks", "reward_log:x"));                       // 정수 아님
    assertThrows(org.apache.kafka.common.config.ConfigException.class,
        () -> smt("partition.blocks", "reward_log:-1"));                      // 음수
    assertThrows(org.apache.kafka.common.config.ConfigException.class,
        () -> smt("partition.blocks", "reward_log:0,reward_log:1"));           // 토픽 중복
    assertThrows(org.apache.kafka.common.config.ConfigException.class,
        () -> smt("partition.blocks", "reward_log"));                         // 형식
  }

  @Test
  void 같은_입력은_블록을_적용해도_같은_결과다() {
    var t = smt("table.prefix", "reward_log", "partition.blocks", "reward_log_stg:2");
    assertEquals(insertId(t.apply(at("reward_log_stg", 1, 5))),
                 insertId(t.apply(at("reward_log_stg", 1, 5))));
  }

  @Test
  void 파티션이_블록_폭_이상이면_죽는다() {
    // 파티션을 늘려 블록이 겹치게 됐을 때 조용히 지나가지 않는다.
    var t = smt("table.prefix", "reward_log",
        "partition.blocks", "reward_log:0,svc_prd_reward:1", "partition.block.size", "3");
    assertEquals(2, t.apply(at("reward_log", 2, 1)).kafkaPartition());      // 폭 안: 통과
    assertEquals(3, t.apply(at("svc_prd_reward", 0, 1)).kafkaPartition());  // 블록 1 × 3 + 0
    var e = assertThrows(DataException.class, () -> t.apply(at("reward_log", 3, 1)));
    assertTrue(e.getMessage().contains("block.size"));
  }

  @Test
  void 블록_폭은_설정으로_바꿀_수_있고_기본값은_1000이다() {
    assertEquals(2000, smt("table.prefix", "reward_log", "partition.blocks", "reward_log_stg:2")
        .apply(at("reward_log_stg", 0, 1)).kafkaPartition());
    assertEquals(20, smt("table.prefix", "reward_log", "partition.blocks", "reward_log_stg:2",
        "partition.block.size", "10").apply(at("reward_log_stg", 0, 1)).kafkaPartition());
    assertThrows(org.apache.kafka.common.config.ConfigException.class,
        () -> smt("partition.blocks", "a:0", "partition.block.size", "0"));
  }

  @Test
  void 블록번호_곱_폭이_int_를_넘으면_configure_에서_잡힌다() {
    assertThrows(org.apache.kafka.common.config.ConfigException.class,
        () -> smt("partition.blocks", "a:3000000", "partition.block.size", "1000"));
  }
}
