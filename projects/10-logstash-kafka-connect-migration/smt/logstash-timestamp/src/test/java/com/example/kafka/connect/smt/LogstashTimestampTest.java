package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.transforms.InsertField;
import org.junit.jupiter.api.Test;

import java.time.Instant;
import java.util.ArrayList;
import java.util.Date;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;

/**
 * 입력값은 2026-11-10 prd Kafka 에서 본 형식이다(값 자체는 테스트용).
 * 기대값은 Logstash 7.x 와 같은 Joda 경로(2.10.10)로 직접 돌려 얻은 출력과 같다.
 */
class LogstashTimestampTest {

  /** 2026-11-10T08:05:27.637Z — 필드 값과 다른 시각. */
  private static final long KAFKA_TS = 1794297927637L;

  private LogstashTimestamp<SinkRecord> smt(String... kv) {
    Map<String, String> cfg = new HashMap<>();
    for (int i = 0; i < kv.length; i += 2) {
      cfg.put(kv[i], kv[i + 1]);
    }
    LogstashTimestamp<SinkRecord> t = new LogstashTimestamp.Value<>();
    t.configure(cfg);
    return t;
  }

  private static SinkRecord record(Object value, Long ts) {
    return new SinkRecord("service-c_event_prd_x", 0, null, null, null, value, 42L, ts,
        ts == null ? TimestampType.NO_TIMESTAMP_TYPE : TimestampType.CREATE_TIME);
  }

  private static SinkRecord record(Object value) {
    return record(value, KAFKA_TS);
  }

  private static Map<String, Object> json(Object... kv) {
    Map<String, Object> m = new LinkedHashMap<>();
    for (int i = 0; i < kv.length; i += 2) {
      m.put((String) kv[i], kv[i + 1]);
    }
    return m;
  }

  @SuppressWarnings("unchecked")
  private static Map<String, Object> valueOf(SinkRecord r) {
    return (Map<String, Object>) r.value();
  }

  private String ts(Object input) {
    return (String) valueOf(smt().apply(record(json("@timestamp", input, "a", 1)))).get("@timestamp");
  }

  // ── 형식 ──────────────────────────────────────────────────────────────────

  @Test
  void Z_밀리초는_그대로() {
    assertEquals("2026-11-10T08:05:25.638Z", ts("2026-11-10T08:05:25.638Z"));
  }

  @Test
  void 나노초는_밀리초로_버린다() {
    // coupon_prd_use / service-c_points_* 형식
    assertEquals("2026-11-10T08:03:34.921Z", ts("2026-11-10T08:03:34.921584116Z"));
    assertEquals("2026-11-10T08:05:25.638Z", ts("2026-11-10T08:05:25.638079582Z"));
    // 4번째 자리가 5 이상이어도 올리지 않는다 (Joda 실측: .638999999Z → .638Z)
    assertEquals("2026-11-10T08:05:25.638Z", ts("2026-11-10T08:05:25.638999999Z"));
    // 올림이었다면 초·분·일이 넘어갔을 값
    assertEquals("2026-11-10T23:59:59.999Z", ts("2026-11-10T23:59:59.9999Z"));
  }

  @Test
  void KST_오프셋은_UTC_로_바꾼다() {
    // service-c_event_prd_* 형식
    assertEquals("2026-11-10T08:04:23.902Z", ts("2026-11-10T17:04:23.902+09:00"));
    assertEquals("2026-11-10T08:04:23.902Z", ts("2026-11-10T17:04:23.902+0900"));
  }

  @Test
  void 소수부가_없거나_짧아도_3자리로_쓴다() {
    assertEquals("2026-11-10T08:05:25.000Z", ts("2026-11-10T08:05:25Z"));
    assertEquals("2026-11-10T08:05:25.500Z", ts("2026-11-10T08:05:25.5Z"));
  }

  @Test
  void 날짜만_있는_값과_오프셋_없는_값은_default_timezone_으로_읽는다() {
    // Joda dateTimeParser 도 받는 형태 (Joda 실측: 2026-11-10 → 2026-11-10T00:00:00.000Z, JVM UTC)
    assertEquals("2026-11-10T00:00:00.000Z", ts("2026-11-10"));
    assertEquals("2026-11-10T08:05:25.000Z", ts("2026-11-10T08:05:25"));
    var kst = smt("default.timezone", "Asia/Seoul");
    assertEquals("2026-11-09T23:05:25.000Z",
        valueOf(kst.apply(record(json("@timestamp", "2026-11-10T08:05:25")))).get("@timestamp"));
  }

  @Test
  void Date_값도_받는다() {
    assertEquals("2026-11-10T08:05:27.637Z", ts(new Date(KAFKA_TS)));
  }

  @Test
  void 다시_적용해도_같다() {
    var t = smt("copy.to", "consumer_timestamp");
    var once = t.apply(record(json("@timestamp", "2026-11-10T17:04:23.902123+09:00")));
    var twice = t.apply(once);
    assertEquals(valueOf(once), valueOf(twice));
    assertEquals("2026-11-10T08:04:23.902Z", valueOf(twice).get("@timestamp"));
  }

  // ── precision: Logstash 7.10.2 / 8.9.1 실행 결과 그대로 ───────────────────
  //   docker.elastic.co/logstash/logstash:<v>, input{stdin{codec=>json_lines}} output{stdout{codec=>json_lines}}, TZ=UTC
  //   { 입력, 7.10.2 출력(millis), 8.9.1 출력(logstash8) }
  private static final String[][] LOGSTASH_RUNS = {
      {"2026-11-10T08:03:34.921584116Z", "2026-11-10T08:03:34.921Z", "2026-11-10T08:03:34.921584116Z"},
      {"2026-11-10T08:03:34.921584110Z", "2026-11-10T08:03:34.921Z", "2026-11-10T08:03:34.921584110Z"},
      {"2026-11-10T08:05:25.638999999Z", "2026-11-10T08:05:25.638Z", "2026-11-10T08:05:25.638999999Z"},
      {"2026-11-10T08:03:34.921584Z", "2026-11-10T08:03:34.921Z", "2026-11-10T08:03:34.921584Z"},
      {"2026-11-10T08:03:34.9215Z", "2026-11-10T08:03:34.921Z", "2026-11-10T08:03:34.921500Z"},
      {"2026-11-10T08:03:34.9215841Z", "2026-11-10T08:03:34.921Z", "2026-11-10T08:03:34.921584100Z"},
      {"2026-11-10T08:05:25.638Z", "2026-11-10T08:05:25.638Z", "2026-11-10T08:05:25.638Z"},
      {"2026-11-10T08:05:25.600Z", "2026-11-10T08:05:25.600Z", "2026-11-10T08:05:25.600Z"},
      {"2026-11-10T08:05:25.5Z", "2026-11-10T08:05:25.500Z", "2026-11-10T08:05:25.500Z"},
      {"2026-11-10T08:05:25Z", "2026-11-10T08:05:25.000Z", "2026-11-10T08:05:25.000Z"},
      {"2026-11-10T08:05:25.000Z", "2026-11-10T08:05:25.000Z", "2026-11-10T08:05:25.000Z"},
      {"2026-11-10T17:04:23.902+09:00", "2026-11-10T08:04:23.902Z", "2026-11-10T08:04:23.902Z"},
      {"2026-11-11T08:59:59.999999999+09:00", "2026-11-10T23:59:59.999Z", "2026-11-10T23:59:59.999999999Z"},
      {"2026-11-10T17:04:23.902+0900", "2026-11-10T08:04:23.902Z", "2026-11-10T08:04:23.902Z"},
      {"2026-11-10T08:05:25.123", "2026-11-10T08:05:25.123Z", "2026-11-10T08:05:25.123Z"},
      {"2026-11-10", "2026-11-10T00:00:00.000Z", "2026-11-10T00:00:00.000Z"},
  };

  @Test
  void precision_millis_는_Logstash_7_10_2_와_같다() {
    var t = smt();  // 기본값 millis
    for (String[] run : LOGSTASH_RUNS) {
      assertEquals(run[1], valueOf(t.apply(record(json("@timestamp", run[0])))).get("@timestamp"), run[0]);
    }
  }

  @Test
  void precision_logstash8_은_Logstash_8_9_1_과_같다() {
    var t = smt("precision", "logstash8");
    for (String[] run : LOGSTASH_RUNS) {
      assertEquals(run[2], valueOf(t.apply(record(json("@timestamp", run[0])))).get("@timestamp"), run[0]);
    }
  }

  @Test
  void logstash8_필드가_없으면_레코드_시각_3자리() {
    var t = smt("precision", "logstash8", "copy.to", "consumer_timestamp");
    var out = valueOf(t.apply(record(json("message", "x"))));
    assertEquals("2026-11-10T08:05:27.637Z", out.get("@timestamp"));
    assertEquals("2026-11-10T08:05:27.637Z", out.get("consumer_timestamp"));
    // 레코드 시각이 정확히 초 단위여도 .000Z (8.x 의 nano == 0 분기)
    var whole = valueOf(t.apply(record(json("message", "x"), 1794297927000L)));
    assertEquals("2026-11-10T08:05:27.000Z", whole.get("@timestamp"));
  }

  @Test
  void logstash8_파싱_실패도_Logstash_처럼() {
    var out = valueOf(smt("precision", "logstash8").apply(record(json("@timestamp", "not-a-date", "tags", "x"))));
    assertEquals("not-a-date", out.get("_@timestamp"));
    assertEquals(List.of("x", "_timestampparsefailure"), out.get("tags"));
    assertEquals("2026-11-10T08:05:27.637Z", out.get("@timestamp"));
  }

  @Test
  void logstash8_도_다시_적용하면_그대로이고_index_날짜는_UTC() {
    var t = smt("precision", "logstash8");
    var shard = new DateShardedTopic<SinkRecord>();
    shard.configure(Map.of("timezone", "UTC", "separator", "-", "table.prefix", "service-a"));
    var once = t.apply(record(json("@timestamp", "2026-11-11T08:59:59.999999999+09:00")));
    assertEquals(valueOf(once), valueOf(t.apply(once)));
    assertEquals("service-a-20261110", shard.apply(once).topic());
  }

  // ── 필드 없음 → 레코드 시각 ──────────────────────────────────────────────

  @Test
  void 필드가_없으면_레코드_타임스탬프로_채운다() {
    var out = valueOf(smt().apply(record(json("message", "hello"))));
    assertEquals("2026-11-10T08:05:27.637Z", out.get("@timestamp"));
    assertEquals("hello", out.get("message"));
  }

  @Test
  void 값이_null_이면_없는_것과_같다() {
    var out = valueOf(smt().apply(record(json("@timestamp", null))));
    assertEquals("2026-11-10T08:05:27.637Z", out.get("@timestamp"));
    assertFalse(out.containsKey("_@timestamp"));
  }

  @Test
  void 같은_레코드는_몇_번을_처리해도_같은_값이다() {
    var t = smt();
    var r = record(json("message", "x"));
    assertEquals(valueOf(t.apply(r)), valueOf(t.apply(r)));
  }

  @Test
  void 필드도_레코드_시각도_없으면_예외() {
    assertThrows(DataException.class, () -> smt().apply(record(json("message", "x"), null)));
  }

  @Test
  void copy_to_는_같은_값을_같은_형식으로_쓴다() {
    var t = smt("copy.to", "consumer_timestamp");
    var missing = valueOf(t.apply(record(json("message", "x"))));
    assertEquals("2026-11-10T08:05:27.637Z", missing.get("@timestamp"));
    assertEquals("2026-11-10T08:05:27.637Z", missing.get("consumer_timestamp"));

    var present = valueOf(t.apply(record(json("@timestamp", "2026-11-10T17:04:23.902+09:00"))));
    assertEquals("2026-11-10T08:04:23.902Z", present.get("consumer_timestamp"));
  }

  @Test
  void 원본_Map_을_바꾸지_않고_키_순서를_유지한다() {
    var in = json("a", 1, "@timestamp", "2026-11-10T17:04:23.902+09:00", "b", 2);
    var out = valueOf(smt().apply(record(in)));
    assertEquals("2026-11-10T17:04:23.902+09:00", in.get("@timestamp"));
    assertEquals(List.of("a", "@timestamp", "b"), new ArrayList<>(out.keySet()));
  }

  // ── UTC 자정 경계 + DateShardedTopic ─────────────────────────────────────

  @Test
  void KST_08시59분은_전날_09시는_당일_index() {
    var ts = smt();
    var shard = new DateShardedTopic<SinkRecord>();
    shard.configure(Map.of(
        "date.field", "@timestamp", "timezone", "UTC", "on.missing", "record.timestamp",
        "separator", "-", "table.prefix", "service-c_event_logic_application_log"));

    var before = shard.apply(ts.apply(record(json("@timestamp", "2026-11-11T08:59:59.999999+09:00"))));
    assertEquals("2026-11-10T23:59:59.999Z", valueOf(before).get("@timestamp"));
    assertEquals("service-c_event_logic_application_log-20261110", before.topic());

    var after = shard.apply(ts.apply(record(json("@timestamp", "2026-11-11T09:00:00.000+09:00"))));
    assertEquals("2026-11-11T00:00:00.000Z", valueOf(after).get("@timestamp"));
    assertEquals("service-c_event_logic_application_log-20261111", after.topic());
  }

  @Test
  void 버림이라_자정_직전_나노초가_다음날로_넘어가지_않는다() {
    var shard = new DateShardedTopic<SinkRecord>();
    shard.configure(Map.of("timezone", "UTC", "separator", "-", "table.prefix", "x"));
    var out = shard.apply(smt().apply(record(json("@timestamp", "2026-11-10T23:59:59.999999999Z"))));
    assertEquals("2026-11-10T23:59:59.999Z", valueOf(out).get("@timestamp"));
    assertEquals("x-20261110", out.topic());
  }

  @Test
  void 필드가_없으면_index_날짜도_레코드_시각() {
    var shard = new DateShardedTopic<SinkRecord>();
    shard.configure(Map.of("timezone", "UTC", "separator", "-", "date.format", "yyyy-MM-dd",
        "table.prefix", "service-a"));
    var out = shard.apply(smt("copy.to", "consumer_timestamp").apply(record(json("message", "x"))));
    assertEquals("service-a-2026-11-10", out.topic());
  }

  @Test
  void InsertField_로_version_을_붙일_수_있다() {
    var insert = new InsertField.Value<SinkRecord>();
    insert.configure(Map.of("static.field", "@version", "static.value", "1"));
    var out = valueOf(insert.apply(smt().apply(record(json("message", "x")))));
    assertEquals("1", out.get("@version"));
  }

  // ── 파싱 실패 ─────────────────────────────────────────────────────────────

  @Test
  void 파싱_실패는_Logstash_처럼_원값_보존과_태그() {
    var out = valueOf(smt().apply(record(json("@timestamp", "not-a-date"))));
    assertEquals("2026-11-10T08:05:27.637Z", out.get("@timestamp"));
    assertEquals("not-a-date", out.get("_@timestamp"));
    assertEquals(List.of("_timestampparsefailure"), out.get("tags"));
  }

  @Test
  void 숫자_epoch_도_Logstash_처럼_실패로_본다() {
    var out = valueOf(smt().apply(record(json("@timestamp", 1794297927637L))));
    assertEquals("2026-11-10T08:05:27.637Z", out.get("@timestamp"));
    assertEquals(1794297927637L, out.get("_@timestamp"));
  }

  @Test
  void 기존_tags_에_덧붙인다() {
    var list = valueOf(smt().apply(record(json("@timestamp", "x", "tags", List.of("a")))));
    assertEquals(List.of("a", "_timestampparsefailure"), list.get("tags"));
    var str = valueOf(smt().apply(record(json("@timestamp", "x", "tags", "a"))));
    assertEquals(List.of("a", "_timestampparsefailure"), str.get("tags"));
    var dup = valueOf(smt().apply(record(json("@timestamp", "x", "tags", List.of("_timestampparsefailure")))));
    assertEquals(List.of("_timestampparsefailure"), dup.get("tags"));
  }

  @Test
  void 빈_문자열도_파싱_실패() {
    var out = valueOf(smt().apply(record(json("@timestamp", ""))));
    assertEquals("", out.get("_@timestamp"));
  }

  @Test
  void on_invalid_fail_이면_예외() {
    assertThrows(DataException.class,
        () -> smt("on.invalid", "fail").apply(record(json("@timestamp", "not-a-date"))));
  }

  // ── 값 타입 ──────────────────────────────────────────────────────────────

  @Test
  void null_값은_그대로_통과() {
    var r = record(null);
    assertSame(r, smt().apply(r));
    assertNull(smt().apply(r).value());
  }

  @Test
  void Map_이_아닌_값은_그대로_통과() {
    var r = record("plain text");
    assertSame(r, smt().apply(r));
  }

  @Test
  void Struct_는_지원하지_않는다() {
    Schema s = SchemaBuilder.struct().field("@timestamp", Schema.STRING_SCHEMA).build();
    var r = new SinkRecord("t", 0, null, null, s,
        new Struct(s).put("@timestamp", "2026-11-10T08:05:25.638Z"), 0L, KAFKA_TS, TimestampType.CREATE_TIME);
    assertThrows(DataException.class, () -> smt().apply(r));
  }

  // ── 설정 ──────────────────────────────────────────────────────────────────

  @Test
  void 잘못된_설정은_거부() {
    assertThrows(ConfigException.class, () -> smt("default.timezone", "Mars/Base"));
    assertThrows(ConfigException.class, () -> smt("on.invalid", "now"));
    assertThrows(ConfigException.class, () -> smt("precision", "nanos"));
    assertThrows(ConfigException.class, () -> smt("copy.to", "@timestamp"));
    assertThrows(ConfigException.class, () -> smt("field", " "));
  }

  @Test
  void format_은_UTC_밀리초_3자리() {
    assertEquals("1970-01-01T00:00:00.000Z", LogstashTimestamp.format(Instant.EPOCH));
  }
}
