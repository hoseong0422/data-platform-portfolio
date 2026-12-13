package com.example.kafka.connect.smt;

import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.data.SchemaAndValue;
import org.apache.kafka.connect.header.ConnectHeaders;
import org.apache.kafka.connect.header.Headers;
import org.apache.kafka.connect.json.JsonConverter;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.storage.HeaderConverter;
import org.apache.kafka.connect.storage.SimpleHeaderConverter;
import org.apache.kafka.connect.storage.StringConverter;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/** 테스트용 DLQ 레코드. 워커가 DLQ 토픽을 읽을 때와 같은 경로로 헤더·값을 만든다. */
final class Dlq {

  private static final JsonConverter JSON = new JsonConverter();

  static {
    JSON.configure(Map.of("schemas.enable", "false"), false);
  }

  private Dlq() {
  }

  /** 워커 기본 header.converter. */
  static HeaderConverter simple() {
    SimpleHeaderConverter c = new SimpleHeaderConverter();
    c.configure(Map.of());
    return c;
  }

  /** 재처리 커넥터에 권하는 header.converter. */
  static HeaderConverter string() {
    StringConverter c = new StringConverter();
    c.configure(Map.of("converter.type", "header"));
    return c;
  }

  /** 워커의 JsonConverter(schemas.enable=false)가 만드는 값. */
  static Object json(String topic, String s) {
    return JSON.toConnectData(topic, s.getBytes(StandardCharsets.UTF_8)).value();
  }

  /** 원본 레코드(원래 커넥터가 읽는 것). */
  static SinkRecord original(String topic, int partition, long offset, long ts, String value) {
    return new SinkRecord(topic, partition, null, "k-" + offset, null, json(topic, value), offset, ts,
        TimestampType.CREATE_TIME);
  }

  /** Kafka 3.9.1 DeadLetterQueueReporter.populateContextHeaders 와 같은 헤더(값 = String.valueOf 의 UTF-8 바이트). */
  static List<Map.Entry<String, byte[]>> reporterHeaders(String connector, String topic, int partition, long offset) {
    List<Map.Entry<String, byte[]>> h = new ArrayList<>();
    h.add(Map.entry("__connect.errors.topic", bytes(topic)));
    h.add(Map.entry("__connect.errors.partition", bytes(String.valueOf(partition))));
    h.add(Map.entry("__connect.errors.offset", bytes(String.valueOf(offset))));
    h.add(Map.entry("__connect.errors.connector.name", bytes(connector)));
    h.add(Map.entry("__connect.errors.task.id", bytes("0")));
    h.add(Map.entry("__connect.errors.stage", bytes("TASK_PUT")));
    h.add(Map.entry("__connect.errors.class.name", bytes("org.apache.kafka.connect.sink.SinkTask")));
    h.add(Map.entry("__connect.errors.exception.class.name", bytes("java.lang.Exception")));
    h.add(Map.entry("__connect.errors.exception.message", bytes("Encountered a version conflict when executing batch 1 of 1"
        + " records. Rest status: BAD_REQUEST, Action id: x+0+1, Error message: OpenSearchException[OpenSearch exception "
        + "[type=mapper_parsing_exception, reason=failed to parse field [a] of type [long]]]")));
    h.add(Map.entry("__connect.errors.exception.stacktrace", bytes("java.lang.Exception: ...\n\tat a.b(C.java:1)")));
    return h;
  }

  /**
   * DLQ 토픽에서 읽은 레코드. 키·값·타임스탬프는 원본 그대로(DeadLetterQueueReporter 가 복사), 헤더는 WorkerSinkTask.convertHeadersFor
   * 처럼 header.converter 로 하나씩 읽는다.
   */
  static SinkRecord fromDlq(SinkRecord original, String dlqTopic, long dlqOffset, HeaderConverter hc,
                            List<Map.Entry<String, byte[]>> rawHeaders, String rawValue) {
    Headers headers = new ConnectHeaders();
    for (Map.Entry<String, byte[]> e : rawHeaders) {
      SchemaAndValue sv = hc.toConnectHeader(dlqTopic, e.getKey(), e.getValue());
      headers.add(e.getKey(), sv);
    }
    return new SinkRecord(dlqTopic, 0, null, original.key(), null, json(dlqTopic, rawValue), dlqOffset,
        original.timestamp(), original.timestampType(), headers);
  }

  static byte[] bytes(String s) {
    return s.getBytes(StandardCharsets.UTF_8);
  }

  /** Aiven OpenSearch 3.1.1 DocumentIDStrategy.TOPIC_PARTITION_OFFSET 과 같은 식. */
  static String docId(SinkRecord r) {
    return String.format("%s+%s+%s", r.topic(), r.kafkaPartition(), r.kafkaOffset());
  }
}
