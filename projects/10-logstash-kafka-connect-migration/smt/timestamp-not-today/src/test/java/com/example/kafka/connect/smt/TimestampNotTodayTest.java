package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.data.Timestamp;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.transforms.Filter;
import org.apache.kafka.connect.transforms.Transformation;
import org.junit.jupiter.api.Test;

import java.io.DataInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.util.ArrayList;
import java.util.Date;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * {@code true} = 당일 아님 = Filter 가 버린다.
 *
 * <p>KST 자정 = 15:00 UTC. 레코드 시각 두 개를 경계 양쪽에 둔다.
 */
class TimestampNotTodayTest {

  /** 2026-11-11T14:59:59.999Z = KST 2026-11-11 23:59:59.999. */
  private static final long REC_A = 1794409199999L;
  /** 2026-11-11T15:00:00.000Z = KST 2026-11-12 00:00:00.000. */
  private static final long REC_B = 1794409200000L;

  private static TimestampNotToday<SinkRecord> pred(String... kv) {
    Map<String, String> cfg = new HashMap<>();
    for (int i = 0; i < kv.length; i += 2) {
      cfg.put(kv[i], kv[i + 1]);
    }
    TimestampNotToday<SinkRecord> p = new TimestampNotToday<>();
    p.configure(cfg);
    return p;
  }

  private static SinkRecord record(Object value, Long ts) {
    return new SinkRecord("event_request", 0, null, null, null, value, 42L, ts,
        ts == null ? TimestampType.NO_TIMESTAMP_TYPE : TimestampType.CREATE_TIME);
  }

  private static Map<String, Object> json(Object... kv) {
    Map<String, Object> m = new LinkedHashMap<>();
    for (int i = 0; i < kv.length; i += 2) {
      m.put((String) kv[i], kv[i + 1]);
    }
    return m;
  }

  /** 값이 null 이면 필드를 넣지 않는다. */
  private static boolean notToday(Object ts, long rec) {
    Map<String, Object> v = ts == null ? json("a", 1) : json("@timestamp", ts, "a", 1);
    return pred().test(record(v, rec));
  }

  // ── KST 자정 경계 ─────────────────────────────────────────────────────────

  @Test
  void 자정_경계_이벤트_x_레코드_4조합() {
    String before = "2026-11-11T14:59:59.999999999Z"; // KST 11-11 23:59:59.999999999
    String after = "2026-11-11T15:00:00Z";            // KST 11-12 00:00
    assertFalse(notToday(before, REC_A));
    assertTrue(notToday(after, REC_A));   // 미래(다음날) 이벤트도 버린다
    assertTrue(notToday(before, REC_B));  // 전날 이벤트
    assertFalse(notToday(after, REC_B));
  }

  @Test
  void KST_오프셋과_콜론_없는_오프셋() {
    assertFalse(notToday("2026-11-11T23:59:59.999+09:00", REC_A));
    assertTrue(notToday("2026-11-12T00:00:00+09:00", REC_A));
    assertFalse(notToday("2026-11-12T00:00:00.123456789+09:00", REC_B));
    assertFalse(notToday("2026-11-12T00:00:00+0900", REC_B));
    assertFalse(notToday("2026-11-11T14:59:59.9999999+0000", REC_A)); // ofw_applog 형식
    assertTrue(notToday("2026-11-11T15:00:00.000+0000", REC_A));
  }

  @Test
  void 나노초는_날짜를_넘기지_않는다() {
    // Logstash 7.x 는 밀리초로 버리고 8.x 는 보존한다. 어느 쪽이든 자정 직전은 직전이다.
    assertFalse(notToday("2026-11-11T14:59:59.999999999Z", REC_A));
    assertTrue(notToday("2026-11-11T14:59:59.999999999Z", REC_B));
  }

  // ── 버리지 않는 경우 ──────────────────────────────────────────────────────

  @Test
  void 필드가_없거나_null_이면_통과() {
    assertFalse(notToday(null, REC_A));
    Map<String, Object> v = json("@timestamp", null);
    assertFalse(pred().test(record(v, REC_A)));
  }

  @Test
  void 파싱_실패는_통과() {
    // Logstash 는 _timestampparsefailure + 수신 시각 → "오늘" → 통과
    assertFalse(notToday("not-a-date", REC_A));
    assertFalse(notToday("", REC_A));
    assertFalse(notToday("   ", REC_A));
    assertFalse(notToday(1794409199999L, REC_B)); // 숫자 epoch 도 Logstash 는 실패로 본다
    assertFalse(notToday(true, REC_B));
  }

  @Test
  void 레코드_시각이_없으면_통과() {
    Map<String, Object> v = json("@timestamp", "2020-01-01T00:00:00Z");
    assertFalse(pred().test(record(v, null)));
    assertFalse(pred().test(record(v, -1L))); // RecordBatch.NO_TIMESTAMP
  }

  @Test
  void tombstone_과_Map_이_아닌_값은_통과() {
    assertFalse(pred().test(record(null, REC_A)));
    assertFalse(pred().test(record("2020-01-01T00:00:00Z", REC_A)));
    assertFalse(pred().test(record(List.of(1, 2), REC_A)));
  }

  // ── 값 타입 ───────────────────────────────────────────────────────────────

  @Test
  void Date_값을_읽는다() {
    assertFalse(notToday(new Date(REC_A), REC_A));
    assertTrue(notToday(new Date(REC_B), REC_A));
  }

  @Test
  void Struct_는_읽기만_한다() {
    Schema schema = SchemaBuilder.struct()
        .field("@timestamp", Schema.OPTIONAL_STRING_SCHEMA)
        .field("ts", Timestamp.builder().optional().build())
        .field("a", Schema.INT32_SCHEMA)
        .build();
    Struct today = new Struct(schema).put("@timestamp", "2026-11-11T14:00:00Z").put("a", 1);
    Struct yesterday = new Struct(schema).put("@timestamp", "2026-11-10T14:00:00Z").put("a", 1);
    Struct empty = new Struct(schema).put("a", 1);
    assertFalse(pred().test(record(today, REC_A)));
    assertTrue(pred().test(record(yesterday, REC_A)));
    assertFalse(pred().test(record(empty, REC_A)));

    // Connect Timestamp 논리 타입(java.util.Date)
    Struct dated = new Struct(schema).put("ts", new Date(REC_B)).put("a", 1);
    assertTrue(pred("field", "ts").test(record(dated, REC_A)));
    // 스키마에 필드가 없으면 통과 (예외 아님)
    assertFalse(pred("field", "nope").test(record(yesterday, REC_A)));
  }

  @Test
  void field_와_timezone_설정() {
    var utc = pred("timezone", "UTC");
    // UTC 기준이면 15:00Z 는 같은 날
    assertFalse(utc.test(record(json("@timestamp", "2026-11-11T15:00:00Z"), REC_A)));
    assertTrue(utc.test(record(json("@timestamp", "2026-11-10T23:59:59Z"), REC_A)));
    var other = pred("field", "timestamp");
    assertTrue(other.test(record(json("timestamp", "2026-11-10T00:00:00Z", "@timestamp", "2026-11-11T14:00:00Z"), REC_A)));
  }

  @Test
  void 오프셋_없는_값은_default_timezone_으로_읽는다() {
    // 2026-11-11T20:00 UTC = KST 11-12 05:00
    assertTrue(notToday("2026-11-11T20:00:00", REC_A));
    assertFalse(notToday("2026-11-11T20:00:00", REC_B));
    // KST 로 읽으면 KST 11-11 20:00
    var kst = pred("default.timezone", "Asia/Seoul");
    assertFalse(kst.test(record(json("@timestamp", "2026-11-11T20:00:00"), REC_A)));
  }

  @Test
  void 잘못된_설정은_거부() {
    assertThrows(ConfigException.class, () -> pred("timezone", "Mars/Base"));
    assertThrows(ConfigException.class, () -> pred("default.timezone", "nope"));
    assertThrows(ConfigException.class, () -> pred("field", " "));
  }

  // ── 재처리 결정론 ─────────────────────────────────────────────────────────

  @Test
  void 판정은_레코드에만_의존한다_과거_레코드도_그_날_기준() {
    // 2020-03-01 에 쓰인 레코드를 오늘 처리해도 "그 레코드의 당일" 이면 통과한다.
    // 현재 시각 기준(Logstash)이면 버려졌을 레코드다.
    long rec2020 = 1583020800000L; // 2020-03-01T00:00:00Z = KST 09:00
    assertFalse(notToday("2020-03-01T08:00:00+09:00", rec2020)); // KST 03-01
    assertTrue(notToday("2020-02-29T23:00:00+09:00", rec2020));  // KST 02-29
  }

  @Test
  void 같은_레코드는_몇_번을_판정해도_같다() {
    var p = pred();
    for (String ts : new String[] {"2026-11-11T14:59:59.999Z", "2026-11-11T15:00:00Z", "x"}) {
      for (long rec : new long[] {REC_A, REC_B}) {
        SinkRecord r = record(json("@timestamp", ts), rec);
        boolean first = p.test(r);
        for (int i = 0; i < 100; i++) {
          assertEquals(first, p.test(r));
          assertEquals(first, pred().test(r)); // 새 인스턴스도
        }
      }
    }
  }

  /**
   * 구조로 보인다: 클래스 파일 상수 풀에 시계를 읽는 메서드·클래스 참조가 없다.
   * (System.currentTimeMillis/nanoTime, Instant/LocalDate/ZonedDateTime/...now, Clock)
   */
  @Test
  void 현재_시각을_읽는_코드가_없다() throws IOException {
    List<String> utf8 = constantPoolUtf8(TimestampNotToday.class);
    assertTrue(utf8.contains("ofEpochMilli"), "상수 풀 파싱이 동작해야 한다");
    for (String banned : new String[] {"currentTimeMillis", "nanoTime", "now", "java/time/Clock",
        "systemDefaultZone", "systemUTC"}) {
      assertFalse(utf8.contains(banned), "시계 참조 발견: " + banned);
    }
  }

  /** JVMS §4.4 상수 풀에서 CONSTANT_Utf8 항목만 꺼낸다. */
  private static List<String> constantPoolUtf8(Class<?> c) throws IOException {
    try (InputStream in = c.getResourceAsStream(c.getSimpleName() + ".class")) {
      assertNotNull(in);
      DataInputStream d = new DataInputStream(in);
      d.readInt();          // magic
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
          default -> throw new IllegalStateException("알 수 없는 상수 풀 태그 " + tag);
        }
      }
      return out;
    }
  }

  // ── Logstash ruby 대조 ────────────────────────────────────────────────────
  //   docker.elastic.co/logstash/logstash:7.10.2 / 8.9.1, stdin json_lines → ruby → stdout, TZ=UTC (2026-11-11 실행)
  //   ruby 는 운영 39개 파이프라인 코드에서 Time.now 를 레코드 시각으로 바꾸고,
  //   @timestamp 가 없거나 못 읽은 경우(Logstash 가 수신 시각을 넣는 경우)의 수신 시각도 레코드 시각으로 둔 것.
  //   두 버전 결과가 30건 모두 같았다. { 입력(null=필드 없음), A 판정, B 판정 }  D=버림, P=통과
  private static final Object[][] LOGSTASH_RUNS = {
      {"2026-11-11T14:59:59.999999999Z", "P", "D"},
      {"2026-11-11T15:00:00Z", "D", "P"},
      {"2026-11-11T23:59:59.999+09:00", "P", "D"},
      {"2026-11-12T00:00:00+09:00", "D", "P"},
      {"2026-11-12T00:00:00.123456789+09:00", "D", "P"},
      {"2026-11-11T14:59:59.9999999+0000", "P", "D"},
      {"2026-11-11T15:00:00.000+0000", "D", "P"},
      {"2026-11-10T14:59:59.999Z", "D", "D"},
      {"2026-11-12T15:00:00Z", "D", "D"},
      {null, "P", "P"},
      {"not-a-date", "P", "P"},
      {1794409199999L, "P", "P"},
      {"", "P", "P"},
      {"2026-11-11", "P", "D"},
      {"2026-11-11T20:00:00", "D", "P"},
  };

  @Test
  void Logstash_ruby_에_now_레코드_시각을_넣은_결과와_같다() {
    for (Object[] row : LOGSTASH_RUNS) {
      assertEquals("D".equals(row[1]), notToday(row[0], REC_A), "A " + row[0]);
      assertEquals("D".equals(row[2]), notToday(row[0], REC_B), "B " + row[0]);
    }
  }

  // ── LogstashTimestamp 와 같은 체인 ────────────────────────────────────────

  /** 런타임의 TransformationStage 처럼: predicate 가 true 면 Filter 를 적용(=null). */
  private static SinkRecord filtered(TimestampNotToday<SinkRecord> p, SinkRecord r) {
    if (r == null) {
      return null;
    }
    Filter<SinkRecord> filter = new Filter<>();
    filter.configure(Map.of());
    return p.test(r) ? filter.apply(r) : r;
  }

  private static Transformation<SinkRecord> logstashTs(String precision) {
    LogstashTimestamp<SinkRecord> t = new LogstashTimestamp.Value<>();
    t.configure(Map.of("precision", precision));
    return t;
  }

  @Test
  void LogstashTimestamp_앞이든_뒤든_결과가_같다() {
    Object[] inputs = {
        "2026-11-11T14:59:59.999999999Z", "2026-11-11T15:00:00Z", "2026-11-12T00:00:00.123456789+09:00",
        "2026-11-11T14:59:59.9999999+0000", "2026-11-10T14:59:59.999Z", "2026-11-12T15:00:00Z",
        null, "not-a-date", 1794409199999L, "", "2026-11-11", "2026-11-11T20:00:00"};
    var p = pred();
    for (String precision : new String[] {"millis", "logstash8"}) {
      var ts = logstashTs(precision);
      for (Object in : inputs) {
        for (long rec : new long[] {REC_A, REC_B}) {
          Map<String, Object> v = in == null ? json("a", 1) : json("@timestamp", in, "a", 1);
          SinkRecord r = record(v, rec);
          SinkRecord predFirstOut = filtered(p, r) == null ? null : ts.apply(r); // predicate → LogstashTimestamp
          SinkRecord tsFirst = filtered(p, ts.apply(r));                         // LogstashTimestamp → predicate
          String msg = precision + " " + in + " @" + rec;
          assertEquals(predFirstOut == null, tsFirst == null, msg);
          if (tsFirst != null) {
            assertEquals(predFirstOut.value(), tsFirst.value(), msg);
          }
          // 위 표와도 같다
          assertEquals(expected(in, rec), tsFirst == null, msg);
        }
      }
    }
  }

  @Test
  void LogstashTimestamp_뒤에서_파싱_실패_레코드는_레코드_시각이라_통과() {
    var ts = logstashTs("millis");
    SinkRecord out = filtered(pred(), ts.apply(record(json("@timestamp", "not-a-date"), REC_A)));
    assertNotNull(out);
    @SuppressWarnings("unchecked")
    Map<String, Object> v = (Map<String, Object>) out.value();
    assertEquals("2026-11-11T14:59:59.999Z", v.get("@timestamp"));
    assertEquals("not-a-date", v.get("_@timestamp"));
    assertNull(filtered(pred(), ts.apply(record(json("@timestamp", "2026-11-10T00:00:00Z"), REC_A))));
  }

  private static boolean expected(Object in, long rec) {
    for (Object[] row : LOGSTASH_RUNS) {
      if (java.util.Objects.equals(row[0], in)) {
        return "D".equals(rec == REC_A ? row[1] : row[2]);
      }
    }
    throw new IllegalArgumentException("표에 없는 입력: " + in);
  }
}
