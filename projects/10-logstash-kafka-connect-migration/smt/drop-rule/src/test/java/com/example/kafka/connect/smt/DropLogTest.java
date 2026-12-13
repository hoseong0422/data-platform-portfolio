package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.log4j.Level;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.slf4j.MDC;

import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Random;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static com.example.kafka.connect.smt.Records.json;
import static com.example.kafka.connect.smt.Records.record;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/** 드랍 로그 형식, 집계, flush. ClickStack 쿼리가 이 형식에 기댄다. */
class DropLogTest {

  private LogCapture logs;
  private final AtomicLong clock = new AtomicLong();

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

  private RecordDrop<SinkRecord> recordDrop(String rule, String interval) {
    Map<String, String> cfg = new HashMap<>(Map.of("rule.name", rule));
    if (interval != null) {
      cfg.put("log.interval.ms", interval);
    }
    RecordDrop<SinkRecord> t = new RecordDrop<>();
    t.configure(cfg);
    t.dropLog().nanoClock(clock::get);
    return t;
  }

  private void at(long seconds) {
    clock.set(TimeUnit.SECONDS.toNanos(seconds));
  }

  private static SinkRecord rec(int partition, long offset) {
    return record(json("{\"a\":1}"), partition, offset);
  }

  @Test
  void 한_줄의_형식_레벨_로거_pilot_패턴() {
    var t = recordDrop("app_log-push-boolean", "0");
    assertNull(t.apply(rec(3, 42)));
    assertEquals(1, logs.events.size());
    var e = logs.events.get(0);
    assertEquals(Level.INFO, e.getLevel());
    assertEquals("com.example.kafka.connect.smt.DropLog", e.getLoggerName());
    assertEquals("org-drop kind=record rule=app_log-push-boolean connector=app_log-es task=0"
        + " topic=app_log partition=3 count=1 offset.min=42 offset.max=42 paths=-", e.getRenderedMessage());
    // pilot 워커 로그 패턴으로 찍으면 otel_logs.Body 가 이렇게 된다(시각 부분 제외)
    String line = logs.rendered.get(0);
    assertTrue(line.matches("\\[[^\\]]+\\] INFO \\[app_log-es\\|task-0\\] org-drop kind=record "
        + "rule=app_log-push-boolean connector=app_log-es task=0 topic=app_log partition=3 count=1 "
        + "offset.min=42 offset.max=42 paths=- \\(com\\.example\\.kafka\\.connect\\.smt\\.DropLog\\)\\n"), line);
  }

  /** ClickStack 쿼리 예와 같은 정규식으로 값이 꺼내지는지 본다(ClickHouse extract 는 RE2, 아래 식은 RE2·Java 공통 문법). */
  @Test
  void 집계_쿼리의_정규식으로_꺼낼_수_있다() {
    var t = recordDrop("r-1.x_y", "0");
    t.apply(rec(11, 7));
    String body = logs.rendered.get(0);
    assertEquals("app_log-es", extract(body, " connector=(\\S+)"));
    assertEquals("r-1.x_y", extract(body, " rule=(\\S+)"));
    assertEquals("record", extract(body, " kind=(\\S+)"));
    assertEquals("1", extract(body, " count=(\\d+)"));
    assertEquals("11", extract(body, " partition=(\\S+)"));
    assertTrue(body.contains("] INFO ") && body.contains(" org-drop "));
  }

  private static String extract(String s, String re) {
    Matcher m = Pattern.compile(re).matcher(s);
    return m.find() ? m.group(1) : null;
  }

  @Test
  void MDC_가_없거나_오프셋_스레드여도_찍힌다() {
    var t = recordDrop("r", "0");
    MDC.clear();
    t.apply(rec(0, 1));
    assertTrue(logs.messages().get(0).contains(" connector=- task=- "), logs.messages().get(0));
    MDC.put(DropLog.MDC_CONNECTOR_CONTEXT, "[my-conn|task-12|offsets] ");
    t.apply(rec(0, 2));
    assertTrue(logs.messages().get(1).contains(" connector=my-conn task=12 "), logs.messages().get(1));
  }

  @Test
  void 주기_집계_첫_드랍은_바로_이후는_주기마다_종료_때_나머지() {
    var t = recordDrop("r", null); // 기본 60000
    at(0);
    t.apply(rec(0, 10));                 // 첫 드랍 → 바로
    at(1);
    t.apply(rec(0, 11));
    at(2);
    t.apply(rec(0, 12));
    assertEquals(1, logs.events.size());
    at(61);
    t.apply(rec(0, 13));                 // 마지막 줄 이후 60초 지남 → 11~13 3건
    at(62);
    t.apply(rec(1, 5));                  // 다른 파티션의 첫 드랍 → 바로
    at(63);
    t.apply(rec(0, 14));                 // 대기
    assertEquals(List.of(
        "org-drop kind=record rule=r connector=app_log-es task=0 topic=app_log partition=0 count=1 offset.min=10 offset.max=10 paths=-",
        "org-drop kind=record rule=r connector=app_log-es task=0 topic=app_log partition=0 count=3 offset.min=11 offset.max=13 paths=-",
        "org-drop kind=record rule=r connector=app_log-es task=0 topic=app_log partition=1 count=1 offset.min=5 offset.max=5 paths=-"),
        logs.messages());
    logs.clear();
    t.close();                           // 남은 1건(14)
    assertEquals(List.of(
        "org-drop kind=record rule=r connector=app_log-es task=0 topic=app_log partition=0 count=1 offset.min=14 offset.max=14 paths=-"),
        logs.messages());
    logs.clear();
    t.close();                           // 두 번 닫아도 더 찍지 않는다
    assertTrue(logs.messages().isEmpty());
  }

  @Test
  void 다른_파티션의_드랍이_밀린_누적을_함께_찍는다() {
    var t = recordDrop("r", "60000");
    at(0);
    t.apply(rec(0, 1));
    at(10);
    t.apply(rec(0, 2));                  // 대기
    at(70);
    t.apply(rec(1, 9));                  // p1 첫 드랍 + p0 밀린 1건
    assertEquals(3, logs.events.size());
    assertTrue(logs.messages().get(1).contains("partition=0 count=1 offset.min=2 offset.max=2"), logs.messages().get(1));
    assertTrue(logs.messages().get(2).contains("partition=1 count=1 offset.min=9 offset.max=9"), logs.messages().get(2));
  }

  private static final Pattern COUNT = Pattern.compile(" count=(\\d+)");

  @Test
  void 줄_수와_상관없이_count_합이_드랍_건수와_같다() {
    Random rnd = new Random(9578);
    var t = recordDrop("r", "60000");
    long time = 0;
    int drops = 5000;
    for (int i = 0; i < drops; i++) {
      time += rnd.nextInt(500); // 0~0.5초 간격(약 20분)
      clock.set(TimeUnit.MILLISECONDS.toNanos(time));
      t.apply(rec(rnd.nextInt(6), i));
    }
    t.close();
    long sum = 0;
    for (String m : logs.messages()) {
      Matcher c = COUNT.matcher(m);
      assertTrue(c.find(), m);
      sum += Long.parseLong(c.group(1));
    }
    assertEquals(drops, sum);
    // 파티션 6개 → 주기(60초)당 파티션마다 최대 한 줄(+ 첫 줄)
    long minutes = TimeUnit.MILLISECONDS.toMinutes(time) + 1;
    assertTrue(logs.events.size() <= 6 * (minutes + 1), logs.events.size() + " 줄");
    assertTrue(logs.events.size() < drops / 20, logs.events.size() + " 줄");
  }

  @Test
  void 원본_토픽_파티션_오프셋을_찍는다() {
    var t = recordDrop("r", "0");
    SinkRecord renamed = rec(4, 77).newRecord("test_css_logic_application-20261119", 0, null, null, null,
        Map.of(), Records.KAFKA_TS);
    t.apply(renamed);
    assertTrue(logs.messages().get(0).contains(" topic=app_log partition=4 count=1 offset.min=77 offset.max=77 "),
        logs.messages().get(0));
  }

  @Test
  void 오프셋이_없는_레코드() {
    var t = recordDrop("r", "0");
    t.apply(new SinkRecord("t", 0, null, null, null, Map.of(), -1L, null, TimestampType.NO_TIMESTAMP_TYPE));
    assertTrue(logs.messages().get(0).endsWith(" count=1 offset.min=- offset.max=- paths=-"), logs.messages().get(0));
  }

  @Test
  void 잘못된_설정은_ConfigException() {
    assertThrows(ConfigException.class, () -> new RecordDrop<SinkRecord>().configure(Map.of()));
    assertThrows(ConfigException.class, () -> new RecordDrop<SinkRecord>().configure(Map.of("rule.name", "")));
    assertThrows(ConfigException.class, () -> new RecordDrop<SinkRecord>().configure(Map.of("rule.name", "a b")));
    assertThrows(ConfigException.class, () -> new RecordDrop<SinkRecord>().configure(Map.of("rule.name", "a=b")));
    assertThrows(ConfigException.class,
        () -> new RecordDrop<SinkRecord>().configure(Map.of("rule.name", "a", "log.interval.ms", "-1")));
    assertThrows(ConfigException.class,
        () -> new RecordDrop<SinkRecord>().configure(Map.of("rule.name", "a", "log.interval.ms", "x")));
  }

  @Test
  void RecordDrop_은_무엇이든_버린다_tombstone_포함() {
    var t = recordDrop("r", "0");
    assertNull(t.apply(record(null)));
    assertNull(t.apply(record("문자열")));
    assertEquals(2, logs.events.size());
    assertEquals("RecordDrop{rule=r}", t.toString());
    // Connect 가 넘기는 type 등 다른 키는 무시한다
    new RecordDrop<SinkRecord>().configure(Map.of("type", RecordDrop.class.getName(), "rule.name", "r"));
  }
}
