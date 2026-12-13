package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.transforms.Filter;
import org.apache.kafka.connect.transforms.Transformation;
import org.junit.jupiter.api.Test;

import java.time.Instant;
import java.time.LocalDate;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.time.temporal.ChronoUnit;
import java.util.Date;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * {@code max.past.days} ≥ 1 — {@code window.timezone}(기본 UTC) 날짜로 센다. {@code true} = 버림.
 *
 * <p>D = 2026-11-10 (UTC).
 */
class TimestampNotTodayMaxPastDaysTest {

  private static long at(String iso) {
    return Instant.parse(iso).toEpochMilli();
  }

  private static TimestampNotToday<SinkRecord> pred(String... kv) {
    Map<String, String> cfg = new HashMap<>();
    for (int i = 0; i < kv.length; i += 2) {
      cfg.put(kv[i], kv[i + 1]);
    }
    TimestampNotToday<SinkRecord> p = new TimestampNotToday<>();
    p.configure(cfg);
    return p;
  }

  private static TimestampNotToday<SinkRecord> n1() {
    return pred("max.past.days", "1");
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

  private static boolean drop(TimestampNotToday<SinkRecord> p, Object ts, String recIso) {
    Map<String, Object> v = ts == null ? json("a", 1) : json("@timestamp", ts, "a", 1);
    return p.test(record(v, at(recIso)));
  }

  // ── N=1, UTC 날짜 ─────────────────────────────────────────────────────────

  @Test
  void 하루_전_날짜는_끝까지_통과() {
    assertFalse(drop(n1(), "2026-11-10T23:59:59.999Z", "2026-11-11T23:59:59.999Z"));
    assertFalse(drop(n1(), "2026-11-10T00:00:00Z", "2026-11-11T23:59:59.999Z"));
  }

  @Test
  void 이틀_전_날짜는_버림() {
    assertTrue(drop(n1(), "2026-11-10T00:00:00Z", "2026-11-12T00:00:00Z"));
    assertTrue(drop(n1(), "2026-11-10T23:59:59.999Z", "2026-11-12T00:00:00Z"));
  }

  @Test
  void 미래_날짜는_버림() {
    assertTrue(drop(n1(), "2026-11-11T00:00:00.000Z", "2026-11-10T23:59:59.999Z"));
    // 같은 날 안에서 이벤트가 레코드보다 늦은 것은 미래 "날짜" 가 아니다 → 통과
    assertFalse(drop(n1(), "2026-11-10T23:59:59.999Z", "2026-11-10T00:00:00Z"));
  }

  @Test
  void 같은_날은_통과() {
    assertFalse(drop(n1(), "2026-11-10T00:00:00Z", "2026-11-10T23:59:59.999Z"));
    assertFalse(drop(n1(), "2026-11-10T12:00:00Z", "2026-11-10T12:00:00Z"));
  }

  @Test
  void KST_오프셋_이벤트는_UTC_날짜로_센다() {
    // 2026-11-11T03:00+09:00 = 2026-11-10T18:00Z → UTC 날짜 D
    String kstEarlyMorning = "2026-11-11T03:00:00+09:00";
    assertFalse(drop(n1(), kstEarlyMorning, "2026-11-11T12:00:00Z")); // UTC 차 1일
    assertTrue(drop(n1(), kstEarlyMorning, "2026-11-12T00:00:00Z"));  // UTC 차 2일
    // 대조: KST 로 세면 같은 레코드가 통과한다(KST 차 1일) — 그러면 이틀 지난 UTC index(D)로 간다
    var kst = pred("max.past.days", "1", "window.timezone", "Asia/Seoul");
    assertFalse(drop(kst, kstEarlyMorning, "2026-11-12T00:00:00Z"));
  }

  @Test
  void 나노초_9자리() {
    assertFalse(drop(n1(), "2026-11-10T23:59:59.999999999Z", "2026-11-11T23:59:59.999Z"));
    assertTrue(drop(n1(), "2026-11-10T23:59:59.999999999Z", "2026-11-12T00:00:00Z"));
    assertTrue(drop(n1(), "2026-11-10T23:59:59.999999999Z", "2026-11-09T23:59:59.999Z")); // 미래
    assertFalse(drop(n1(), "2026-11-11T08:59:59.999999999+09:00", "2026-11-11T23:59:59.999Z"));
  }

  @Test
  void N_2_경계() {
    var n2 = pred("max.past.days", "2");
    assertFalse(drop(n2, "2026-11-10T00:00:00Z", "2026-11-12T23:59:59.999Z"));
    assertTrue(drop(n2, "2026-11-10T23:59:59.999Z", "2026-11-13T00:00:00Z"));
    assertTrue(drop(n2, "2026-11-11T00:00:00Z", "2026-11-10T23:59:59.999Z"));
  }

  @Test
  void N_1_이면_timezone_설정은_쓰지_않는다() {
    // 이벤트 11-10T15:00Z(KST 11-11 00:00), 레코드 11-10T14:59:59.999Z(KST 11-10 23:59).
    // KST 로 세면 미래 날짜라 버려야 하지만, UTC 로는 같은 날 → 통과. timezone 값과 무관하다.
    assertFalse(drop(n1(), "2026-11-10T15:00:00Z", "2026-11-10T14:59:59.999Z"));
    assertFalse(drop(pred("max.past.days", "1", "timezone", "Pacific/Kiritimati"),
        "2026-11-10T15:00:00Z", "2026-11-10T14:59:59.999Z"));
    // window.timezone 은 바꾸면 반영된다
    assertTrue(drop(pred("max.past.days", "1", "window.timezone", "Asia/Seoul"),
        "2026-11-10T15:00:00Z", "2026-11-10T14:59:59.999Z"));
  }

  @Test
  void N_0_이면_window_timezone_은_쓰지_않는다() {
    // 기본 동작(timezone=Asia/Seoul, 같은 날만): window.timezone 을 바꿔도 결과가 같다
    var a = pred();
    var b = pred("max.past.days", "0", "window.timezone", "Pacific/Kiritimati");
    for (String ev : new String[] {"2026-11-10T14:59:59.999Z", "2026-11-10T15:00:00Z", "2026-11-09T23:00:00Z"}) {
      for (String rec : new String[] {"2026-11-10T14:59:59.999Z", "2026-11-10T15:00:00Z"}) {
        assertEquals(drop(a, ev, rec), drop(b, ev, rec), ev + " @" + rec);
      }
    }
    // N=0 은 하루 전도 버린다
    assertTrue(drop(a, "2026-11-10T12:00:00+09:00", "2026-11-11T00:00:00Z")); // KST 11-10 vs KST 11-11
  }

  // ── 버리지 않는 경우는 N 과 무관 ──────────────────────────────────────────

  @Test
  void 판정할_수_없는_레코드는_통과() {
    var p = n1();
    String rec = "2026-11-20T00:00:00Z";
    assertFalse(drop(p, null, rec));
    assertFalse(drop(p, "not-a-date", rec));
    assertFalse(drop(p, "", rec));
    assertFalse(drop(p, 1794409199999L, rec));
    Map<String, Object> v = json("@timestamp", "2020-01-01T00:00:00Z");
    assertFalse(p.test(record(v, null)));
    assertFalse(p.test(record(v, -1L)));
    assertFalse(p.test(record(null, at(rec))));
    assertFalse(p.test(record("2020-01-01T00:00:00Z", at(rec))));
  }

  @Test
  void Struct_와_Date() {
    Schema schema = SchemaBuilder.struct()
        .field("@timestamp", Schema.OPTIONAL_STRING_SCHEMA)
        .field("a", Schema.INT32_SCHEMA)
        .build();
    long rec = at("2026-11-11T12:00:00Z");
    assertFalse(n1().test(record(new Struct(schema).put("@timestamp", "2026-11-10T01:00:00Z").put("a", 1), rec)));
    assertTrue(n1().test(record(new Struct(schema).put("@timestamp", "2026-11-09T23:00:00Z").put("a", 1), rec)));
    assertFalse(n1().test(record(new Struct(schema).put("a", 1), rec)));
    assertFalse(drop(n1(), Date.from(Instant.parse("2026-11-10T00:00:00Z")), "2026-11-11T12:00:00Z"));
    assertTrue(drop(n1(), Date.from(Instant.parse("2026-11-12T00:00:00Z")), "2026-11-11T12:00:00Z"));
  }

  // ── 설정 검증 ─────────────────────────────────────────────────────────────

  @Test
  void 잘못된_설정은_거부() {
    assertThrows(ConfigException.class, () -> pred("max.past.days", "-1"));
    assertThrows(ConfigException.class, () -> pred("max.past.days", "abc"));
    assertThrows(ConfigException.class, () -> pred("max.past.days", "1", "window.timezone", "Mars/Base"));
    // N=0 이어도 오타는 설정 시점에 잡는다(나중에 N 을 올릴 때 터지지 않게)
    assertThrows(ConfigException.class, () -> pred("window.timezone", "nope"));
  }

  @Test
  void 기본값() {
    var p = new TimestampNotToday<SinkRecord>();
    assertEquals(0, p.config().configKeys().get("max.past.days").defaultValue);
    assertEquals("UTC", p.config().configKeys().get("window.timezone").defaultValue);
  }

  // ── 체인: Filter(notToday, N=1) → LogstashTimestamp → DateShardedTopic(UTC) ─

  private static SinkRecord chain(SinkRecord r) {
    TimestampNotToday<SinkRecord> p = n1();
    Filter<SinkRecord> filter = new Filter<>();
    filter.configure(Map.of());
    SinkRecord out = p.test(r) ? filter.apply(r) : r; // TransformationStage 와 같이
    if (out == null) {
      return null;
    }
    Transformation<SinkRecord> ts = new LogstashTimestamp.Value<>();
    ts.configure(Map.of("precision", "millis"));
    DateShardedTopic<SinkRecord> shard = new DateShardedTopic<>();
    shard.configure(Map.of("date.field", "@timestamp", "timezone", "UTC", "separator", "-"));
    return shard.apply(ts.apply(out));
  }

  @Test
  void 통과한_레코드의_index_날짜는_레코드_UTC_날짜보다_0_1일_이전이고_버린_것은_아니다() {
    String[] events = {
        "2026-11-09T23:59:59.999999999Z", "2026-11-10T00:00:00Z", "2026-11-10T23:59:59.999Z",
        "2026-11-11T03:00:00+09:00", "2026-11-11T08:59:59.999+0900", "2026-11-11T09:00:00+09:00",
        "2026-11-11T00:00:00Z", "2026-11-11T23:59:59.999Z", "2026-11-12T00:00:00Z", "2026-11-12T00:00:00+09:00"};
    String[] recs = {"2026-11-10T23:59:59.999Z", "2026-11-11T00:00:00Z", "2026-11-11T23:59:59.999Z"};
    int passed = 0;
    int dropped = 0;
    for (String ev : events) {
      for (String recIso : recs) {
        long rec = at(recIso);
        SinkRecord out = chain(record(json("@timestamp", ev, "a", 1), rec));
        // 기대값은 독립적으로 계산한다(java.time 표준 파서). +0900 은 +09:00 으로 바꿔 읽는다.
        Instant eventInstant = OffsetDateTime.parse(ev.replaceAll("\\+(\\d\\d)(\\d\\d)$", "+$1:$2")).toInstant();
        LocalDate eventUtc = LocalDate.ofInstant(eventInstant, ZoneOffset.UTC);
        LocalDate recUtc = LocalDate.ofInstant(Instant.ofEpochMilli(rec), ZoneOffset.UTC);
        long lag = ChronoUnit.DAYS.between(eventUtc, recUtc);
        String msg = ev + " @" + recIso;
        if (lag == 0 || lag == 1) {
          assertNotNull(out, msg);
          passed++;
          LocalDate indexDay = LocalDate.parse(out.topic().substring("event_request-".length()),
              DateTimeFormatter.BASIC_ISO_DATE);
          assertEquals(eventUtc, indexDay, msg);
          long indexLag = ChronoUnit.DAYS.between(indexDay, recUtc);
          assertTrue(indexLag >= 0 && indexLag <= 1, msg + " → " + out.topic());
        } else {
          assertNull(out, msg + " lag=" + lag);
          dropped++;
        }
      }
    }
    assertTrue(passed > 0 && dropped > 0, "양쪽 경우를 모두 지나야 한다: " + passed + "/" + dropped);
  }

  @Test
  void 체인_예시_KST_새벽_이벤트는_전날_UTC_index() {
    SinkRecord out = chain(record(json("@timestamp", "2026-11-11T03:00:00+09:00"), at("2026-11-11T12:00:00Z")));
    assertNotNull(out);
    assertEquals("event_request-20261110", out.topic());
    assertNull(chain(record(json("@timestamp", "2026-11-11T03:00:00+09:00"), at("2026-11-12T00:00:00Z"))));
  }
}
