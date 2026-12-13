package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.header.ConnectHeaders;
import org.apache.kafka.connect.header.Headers;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.source.SourceRecord;
import org.apache.kafka.connect.storage.HeaderConverter;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import java.io.DataInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class DlqReplayTest {

  private static final String CONNECTOR = "app_log-es";
  private static final String DLQ = "dlq-app_log-es";
  private static final long TS = 1795728000123L; // 2026-11-26T21:20:00.123Z
  private static final String VALUE = "{\"@timestamp\":\"2026-11-26T21:20:00.123Z\",\"trace\":{\"params\":{\"push\":true}}}";

  private static DlqReplay<SinkRecord> smt() {
    DlqReplay<SinkRecord> t = new DlqReplay<>();
    t.configure(Map.of("origin.connector", CONNECTOR));
    return t;
  }

  private static SinkRecord dlqRecord(HeaderConverter hc, List<Map.Entry<String, byte[]>> headers) {
    SinkRecord orig = Dlq.original("app_log", 3, 3878100872L, TS, VALUE);
    return Dlq.fromDlq(orig, DLQ, 17, hc, headers, VALUE);
  }

  private static SinkRecord dlqRecord(HeaderConverter hc) {
    return dlqRecord(hc, Dlq.reporterHeaders(CONNECTOR, "app_log", 3, 3878100872L));
  }

  // ── 되돌리기 ──────────────────────────────────────────────────────────────

  @Test
  void 기본_헤더_컨버터_원래_좌표로_되돌린다() {
    SinkRecord in = dlqRecord(Dlq.simple());
    // SimpleHeaderConverter 는 숫자 문자열을 숫자로 읽는다 — 숫자 경로를 실제로 타는지 확인
    assertInstanceOf(Byte.class, in.headers().lastWithName("__connect.errors.partition").value());
    assertInstanceOf(Long.class, in.headers().lastWithName("__connect.errors.offset").value());

    SinkRecord out = smt().apply(in);
    assertEquals("app_log", out.topic());
    assertEquals(3, out.kafkaPartition());
    assertEquals(3878100872L, out.kafkaOffset());
    assertEquals("app_log+3+3878100872", Dlq.docId(out));
  }

  @Test
  void 문자열_헤더_컨버터_원래_좌표로_되돌린다() {
    SinkRecord in = dlqRecord(Dlq.string());
    assertInstanceOf(String.class, in.headers().lastWithName("__connect.errors.offset").value());
    SinkRecord out = smt().apply(in);
    assertEquals("app_log+3+3878100872", Dlq.docId(out));
  }

  @Test
  void 바이트_헤더도_읽는다() {
    Headers h = new ConnectHeaders();
    h.add("__connect.errors.topic", Dlq.bytes("app_log"), Schema.BYTES_SCHEMA);
    h.add("__connect.errors.partition", Dlq.bytes("3"), Schema.BYTES_SCHEMA);
    h.add("__connect.errors.offset", Dlq.bytes("3878100872"), Schema.BYTES_SCHEMA);
    h.add("__connect.errors.connector.name", Dlq.bytes(CONNECTOR), Schema.BYTES_SCHEMA);
    SinkRecord in = new SinkRecord(DLQ, 0, null, null, null, Map.of(), 17, TS, TimestampType.CREATE_TIME, h);
    assertEquals("app_log+3+3878100872", Dlq.docId(smt().apply(in)));
  }

  @Test
  void 키_값_스키마_타임스탬프_헤더는_그대로() {
    SinkRecord in = dlqRecord(Dlq.simple());
    SinkRecord out = smt().apply(in);
    assertEquals(in.key(), out.key());
    assertSame(in.value(), out.value());
    assertEquals(in.keySchema(), out.keySchema());
    assertEquals(in.valueSchema(), out.valueSchema());
    assertEquals(TS, out.timestamp());
    assertEquals(TimestampType.CREATE_TIME, out.timestampType());
    assertEquals(in.headers(), out.headers());
    // 입력 레코드는 바뀌지 않는다
    assertEquals(DLQ, in.topic());
    assertEquals(17, in.kafkaOffset());
  }

  @Test
  void 원본_좌표_필드도_되살린_좌표다() {
    // RecordDrop·FieldRemove 의 드랍 로그(DropLog)는 originalTopic()/originalKafkaPartition()/originalKafkaOffset() 을 찍는다
    SinkRecord out = smt().apply(dlqRecord(Dlq.simple()));
    assertEquals("app_log", out.originalTopic());
    assertEquals(3, out.originalKafkaPartition());
    assertEquals(3878100872L, out.originalKafkaOffset());
  }

  @Test
  void 헤더가_두_벌이면_첫_번째를_쓴다() {
    // 재처리 커넥터에서 다시 거부된 레코드: 원래 DLQ 레코드의 헤더 + 재처리 커넥터 리포터가 덧붙인 헤더
    List<Map.Entry<String, byte[]>> twice = new ArrayList<>(Dlq.reporterHeaders(CONNECTOR, "app_log", 3, 3878100872L));
    twice.addAll(Dlq.reporterHeaders(CONNECTOR + "-dlqreplay", DLQ, 0, 17));
    for (HeaderConverter hc : List.of(Dlq.simple(), Dlq.string())) {
      SinkRecord out = smt().apply(Dlq.fromDlq(Dlq.original("app_log", 3, 3878100872L, TS, VALUE),
          "dlq-app_log-es-dlqreplay", 5, hc, twice, VALUE));
      assertEquals("app_log+3+3878100872", Dlq.docId(out));
    }
  }

  @Test
  void 같은_원본의_DLQ_복사본은_같은_좌표() {
    SinkRecord orig = Dlq.original("app_log", 3, 3878100872L, TS, VALUE);
    var h = Dlq.reporterHeaders(CONNECTOR, "app_log", 3, 3878100872L);
    String a = Dlq.docId(smt().apply(Dlq.fromDlq(orig, DLQ, 17, Dlq.simple(), h, VALUE)));
    String b = Dlq.docId(smt().apply(Dlq.fromDlq(orig, DLQ, 23, Dlq.simple(), h, VALUE)));
    String c = Dlq.docId(smt().apply(Dlq.fromDlq(orig, DLQ, 4096, Dlq.simple(), h, VALUE)));
    assertEquals(a, b);
    assertEquals(a, c);
  }

  // ── 거부 ─────────────────────────────────────────────────────────────────

  @ParameterizedTest
  @ValueSource(strings = {"__connect.errors.topic", "__connect.errors.partition", "__connect.errors.offset",
      "__connect.errors.connector.name"})
  void 헤더가_없으면_거부(String missing) {
    List<Map.Entry<String, byte[]>> h = new ArrayList<>(Dlq.reporterHeaders(CONNECTOR, "app_log", 3, 1L));
    h.removeIf(e -> e.getKey().equals(missing));
    DataException e = assertThrows(DataException.class, () -> smt().apply(dlqRecord(Dlq.simple(), h)));
    assertTrue(e.getMessage().contains(missing), e.getMessage());
  }

  @Test
  void 헤더가_하나도_없으면_거부() {
    SinkRecord in = new SinkRecord(DLQ, 0, null, null, null, Map.of(), 17, TS, TimestampType.CREATE_TIME);
    DataException e = assertThrows(DataException.class, () -> smt().apply(in));
    assertTrue(e.getMessage().contains("errors.deadletterqueue.context.headers.enable"), e.getMessage());
  }

  @Test
  void 다른_커넥터의_DLQ_는_거부() {
    var h = Dlq.reporterHeaders("svcadm_prd_admin_api_application-es", "svcadm_prd_admin_api_application", 0, 1L);
    DataException e = assertThrows(DataException.class, () -> smt().apply(dlqRecord(Dlq.simple(), h)));
    assertTrue(e.getMessage().contains("svcadm_prd_admin_api_application-es"), e.getMessage());
  }

  @ParameterizedTest
  @ValueSource(strings = {"abc", "-1", "1.5", "", "99999999999999999999"})
  void 오프셋이_0_이상_정수가_아니면_거부(String bad) {
    List<Map.Entry<String, byte[]>> h = new ArrayList<>(Dlq.reporterHeaders(CONNECTOR, "app_log", 3, 1L));
    h.replaceAll(e -> e.getKey().equals("__connect.errors.offset") ? Map.entry(e.getKey(), Dlq.bytes(bad)) : e);
    for (HeaderConverter hc : List.of(Dlq.simple(), Dlq.string())) {
      assertThrows(DataException.class, () -> smt().apply(dlqRecord(hc, h)), bad);
    }
  }

  @Test
  void 파티션이_int_를_넘으면_거부() {
    List<Map.Entry<String, byte[]>> h = new ArrayList<>(Dlq.reporterHeaders(CONNECTOR, "app_log", 3, 1L));
    h.replaceAll(e -> e.getKey().equals("__connect.errors.partition") ? Map.entry(e.getKey(), Dlq.bytes("2147483648")) : e);
    assertThrows(DataException.class, () -> smt().apply(dlqRecord(Dlq.string(), h)));
  }

  @Test
  void 숫자처럼_보이는_토픽은_기본_컨버터로는_거부_문자열_컨버터로는_통과() {
    var h = Dlq.reporterHeaders(CONNECTOR, "007", 0, 5L);
    DataException e = assertThrows(DataException.class, () -> smt().apply(dlqRecord(Dlq.simple(), h)));
    assertTrue(e.getMessage().contains("StringConverter"), e.getMessage());
    assertEquals("007+0+5", Dlq.docId(smt().apply(dlqRecord(Dlq.string(), h))));
  }

  @Test
  void 소스_레코드는_거부() {
    DlqReplay<SourceRecord> t = new DlqReplay<>();
    t.configure(Map.of("origin.connector", CONNECTOR));
    SourceRecord r = new SourceRecord(Map.of(), Map.of(), "t", 0, null, "v");
    assertThrows(DataException.class, () -> t.apply(r));
  }

  @Test
  void origin_connector_는_필수() {
    assertThrows(ConfigException.class, () -> new DlqReplay<SinkRecord>().configure(Map.of()));
    assertThrows(ConfigException.class, () -> new DlqReplay<SinkRecord>().configure(Map.of("origin.connector", "")));
    assertThrows(ConfigException.class, () -> new DlqReplay<SinkRecord>().configure(Map.of("origin.connector", "  ")));
    Map<String, String> extra = new HashMap<>(Map.of("origin.connector", CONNECTOR));
    extra.put("unknown.key", "x"); // ConfigDef 는 모르는 키를 무시한다(Connect 가 type·predicate 등을 섞어 넘긴다)
    new DlqReplay<SinkRecord>().configure(extra);
  }

  // ── 결정론 ────────────────────────────────────────────────────────────────

  /** 판정에 시계·난수가 끼어들지 않는다. 상수 풀에 그런 참조가 없는지 본다. */
  @Test
  void 시계와_난수를_읽는_코드가_없다() throws IOException {
    List<String> utf8 = constantPoolUtf8("DlqReplay");
    assertTrue(utf8.contains("__connect.errors.offset"), "상수 풀 파싱이 동작해야 한다");
    for (String banned : new String[] {"currentTimeMillis", "nanoTime", "now", "java/time/Clock", "java/time/Instant",
        "java/util/Random", "java/util/concurrent/ThreadLocalRandom", "java/util/UUID"}) {
      assertFalse(utf8.contains(banned), "비결정 요소 참조 발견: " + banned);
    }
  }

  /** JVMS §4.4 상수 풀에서 CONSTANT_Utf8 항목만 꺼낸다. */
  private static List<String> constantPoolUtf8(String simpleName) throws IOException {
    try (InputStream in = DlqReplay.class.getResourceAsStream(simpleName + ".class")) {
      assertNotNull(in, simpleName);
      DataInputStream d = new DataInputStream(in);
      d.readInt();
      d.readUnsignedShort();
      d.readUnsignedShort();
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
