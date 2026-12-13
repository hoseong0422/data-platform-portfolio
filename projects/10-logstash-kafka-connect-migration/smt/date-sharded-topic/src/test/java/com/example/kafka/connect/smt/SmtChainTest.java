package com.example.kafka.connect.smt;

import org.apache.kafka.common.record.TimestampType;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.transforms.InsertField;
import org.junit.jupiter.api.Test;
import java.util.Map;
import static org.junit.jupiter.api.Assertions.*;

/** 공개용 합성 입력. 운영 로그와 업무 스키마를 포함하지 않는다. */
class SmtChainTest {
  @Test
  void synthetic_chain_preserves_routing_types_and_replay_result() {
    var insert = new InsertField.Value<SinkRecord>();
    insert.configure(Map.of("static.field", "type", "static.value", "example"));
    var shard = new DateShardedTopic<SinkRecord>();
    shard.configure(Map.of("table.prefix", "events", "date.field", "@timestamp", "timezone", "UTC"));
    var schema = new FixedSchemaJson<SinkRecord>();
    schema.configure(Map.of("fields", "action:string,quantity:int64,type:string", "overflow.field", "", "schema.name", "events"));
    var input = new SinkRecord("events", 0, null, null, null,
        Map.of("@timestamp", "2026-09-15T23:59:59.000Z", "action", "view", "quantity", 1, "extra", "drop"),
        42L, 1789516799000L, TimestampType.CREATE_TIME);
    var first = schema.apply(shard.apply(insert.apply(input)));
    var second = schema.apply(shard.apply(insert.apply(input)));
    assertEquals("events_20260915", first.topic());
    assertEquals(first.topic(), second.topic());
    assertEquals(first.value(), second.value());
    var out = (Struct) first.value();
    assertEquals(3, out.schema().fields().size());
    assertEquals("example", out.getString("type"));
    assertEquals(1L, out.getInt64("quantity"));
    assertNull(out.schema().field("@timestamp"));
    assertNull(out.schema().field("extra"));
    assertTrue(out.schema().fields().stream().allMatch(f -> f.schema().isOptional()));
  }
}
