package com.example.kafka.connect.smt;

import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.json.JsonConverter;
import org.apache.kafka.connect.sink.SinkRecord;

import java.nio.charset.StandardCharsets;
import java.util.Map;

final class Records {

  private static final JsonConverter JSON = new JsonConverter();

  static {
    JSON.configure(Map.of("schemas.enable", "false"), false);
  }

  /** 2026-11-19T03:00:01Z */
  static final long KAFKA_TS = 1795057201000L;

  private Records() {
  }

  /** 워커의 JsonConverter(schemas.enable=false)가 만드는 값과 같은 Map. */
  @SuppressWarnings("unchecked")
  static Map<String, Object> json(String s) {
    return (Map<String, Object>) JSON.toConnectData("app_log", s.getBytes(StandardCharsets.UTF_8)).value();
  }

  static SinkRecord record(Object value) {
    return record(value, 3, 42L);
  }

  static SinkRecord record(Object value, int partition, long offset) {
    return new SinkRecord("app_log", partition, null, null, null, value, offset, KAFKA_TS, TimestampType.CREATE_TIME);
  }
}
