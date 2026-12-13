package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.header.Header;
import org.apache.kafka.connect.sink.SinkRecord;
import org.apache.kafka.connect.transforms.Transformation;

import java.nio.charset.StandardCharsets;
import java.util.Iterator;
import java.util.Map;

/**
 * DLQ 레코드를 다시 넣을 때 레코드의 토픽·파티션·오프셋을 <b>원래 값</b>으로 되돌린다. DLQ 재처리 커넥터의 체인 <b>맨 앞</b>에 둔다.
 *
 * <h2>왜 필요한가</h2>
 * ES 커넥터의 문서 ID 는 {@code key.ignore.id.strategy=topic.partition.offset} 이라
 * {@code record.topic() + "+" + record.kafkaPartition() + "+" + record.kafkaOffset()} 이다(Aiven OpenSearch 3.1.1
 * {@code DocumentIDStrategy}). DLQ 토픽을 그대로 읽으면 오프셋이 DLQ 오프셋이 되어 원래 ID 가 아닌 새 문서가 생기고,
 * DLQ 에 같은 원본이 여러 번 있으면(재시작·리밸런스·커밋 실패 되감기) 문서도 여러 개가 된다.
 * 토픽 이름을 쓰는 SMT({@code DateShardedTopic} 의 {@code table.prefix} 없는 경우, {@code partition.blocks})도 DLQ 토픽
 * 이름을 보고 다른 index 로 보내거나 예외로 죽는다.
 *
 * <p>이 SMT 가 DLQ 헤더({@code __connect.errors.topic}, {@code .partition}, {@code .offset} — Kafka 3.9.1
 * {@code DeadLetterQueueReporter}, 커넥터에 {@code errors.deadletterqueue.context.headers.enable=true} 가 있어야 붙는다)로
 * 원래 좌표를 되살리면, 뒤에 원래 커넥터의 체인을 그대로 둘 때 index 이름·blocks 파티션·문서 ID 가 원래 커넥터가 만들었을 값과 같다.
 * 같은 원본은 같은 {@code _id} 로 덮어써져 ES 에 한 번만 남는다.
 *
 * <h2>오프셋을 어떻게 바꾸나</h2>
 * {@code ConnectRecord#newRecord} 는 오프셋을 받지 않는다(그래서 {@code DateShardedTopic} 은 파티션만 바꾼다). 이 SMT 는
 * {@code newRecord} 대신 {@link SinkRecord} 를 새로 만든다. Kafka 3.9.1 워커에서 이것이 안전한 근거:
 * <ul>
 *   <li>오프셋 커밋은 SMT 이전 원본(DLQ 토픽) 좌표로 한다 — {@code WorkerSinkTask.convertMessages} 의 {@code origOffsets}</li>
 *   <li>체인 결과는 {@code new InternalSinkRecord(context, transformed)} 로 감싸지며 {@code kafkaOffset()} 은 변환 결과 값을,
 *       DLQ 보고에 쓰는 원본 레코드는 {@code context.original()} 을 쓴다 — 다시 거부되면 재처리 커넥터의 DLQ 에 DLQ 레코드가 그대로 간다</li>
 *   <li>Aiven OpenSearch 3.1.1 은 {@code kafkaOffset()} 을 문서 ID 와 로그에만 쓴다({@code record.key} 전략일 때만 외부 버전).
 *       {@code topic.partition.offset} 전략에서는 버전을 붙이지 않아 중복이 덮어쓰기가 된다</li>
 * </ul>
 * 새 레코드의 {@code originalTopic()} 등도 되살린 좌표가 된다 — 뒤의 {@code RecordDrop}·{@code FieldRemove} 드랍 로그는 원래 토픽 좌표를 찍는다.
 *
 * <h2>헤더가 여러 벌일 때</h2>
 * DLQ 리포터는 원본 레코드의 헤더를 복사한 뒤 새 헤더를 <b>덧붙인다</b>. 재처리 커넥터에서 다시 거부된 레코드는 재처리 커넥터의 DLQ 에
 * 두 벌({@code [원래 토픽 좌표, DLQ 좌표]})을 갖고 들어간다. 그래서 각 헤더의 <b>첫 번째</b> 값을 쓴다 — 몇 번을 거쳐도 처음 토픽 좌표다.
 *
 * <h2>헤더 값 형식</h2>
 * 리포터는 값을 UTF-8 문자열 바이트로 쓴다. 워커 기본 {@code SimpleHeaderConverter} 는 숫자 문자열을 {@code Byte}·{@code Long} 등으로
 * 읽으므로 숫자 타입도 받는다. 토픽은 문자열만 받는다 — 숫자처럼 보이는 토픽 이름은 숫자로 읽혀 원래 문자열을 되살릴 수 없다.
 * 재처리 커넥터에는 {@code header.converter=org.apache.kafka.connect.storage.StringConverter} 를 준다(값이 그대로 문자열).
 *
 * <h2>실패</h2>
 * 헤더가 없거나 값을 해석할 수 없거나 {@code origin.connector} 와 다른 커넥터의 DLQ 레코드면 {@link DataException} 을 던진다.
 * {@code errors.tolerance=all} 이면 그 레코드는 재처리 커넥터의 DLQ(stage {@code TRANSFORMATION})로 간다. 원래 ID 를 모르는 레코드를
 * 다른 ID 로 넣지 않으려는 것이다.
 *
 * <pre>
 * transforms=dlqOrigin,notToday,drop,ts,ver,shard          # 원래 커넥터의 transforms 앞에 dlqOrigin 하나만 더한다
 * transforms.dlqOrigin.type=com.example.kafka.connect.smt.DlqReplay
 * transforms.dlqOrigin.origin.connector=app_log-es
 * header.converter=org.apache.kafka.connect.storage.StringConverter
 * </pre>
 */
public class DlqReplay<R extends ConnectRecord<R>> implements Transformation<R> {

  public static final String ORIGIN_CONNECTOR_CONFIG = "origin.connector";

  /** Kafka 3.9.1 {@code DeadLetterQueueReporter} 의 헤더 이름. */
  static final String HEADER_TOPIC = "__connect.errors.topic";
  static final String HEADER_PARTITION = "__connect.errors.partition";
  static final String HEADER_OFFSET = "__connect.errors.offset";
  static final String HEADER_CONNECTOR = "__connect.errors.connector.name";

  private static final ConfigDef CONFIG_DEF = new ConfigDef()
      .define(
          ORIGIN_CONNECTOR_CONFIG,
          Type.STRING,
          ConfigDef.NO_DEFAULT_VALUE,
          new ConfigDef.NonEmptyString(),
          Importance.HIGH,
          "체인을 복사해 온 원래 커넥터 이름. DLQ 레코드의 첫 __connect.errors.connector.name 이 이 값이 아니면 거부한다 "
              + "(다른 커넥터의 DLQ 를 이 체인으로 넣으면 index·ID·변환이 틀린다).");

  private String originConnector;

  @Override
  public void configure(Map<String, ?> configs) {
    Map<String, Object> parsed = CONFIG_DEF.parse(configs);
    originConnector = ((String) parsed.get(ORIGIN_CONNECTOR_CONFIG)).trim();
    if (originConnector.isEmpty()) {
      throw new ConfigException(ORIGIN_CONNECTOR_CONFIG, originConnector, "커넥터 이름이 비어 있다.");
    }
  }

  @Override
  @SuppressWarnings("unchecked")
  public R apply(R record) {
    if (!(record instanceof SinkRecord sink)) {
      throw new DataException("DlqReplay 는 싱크 커넥터 전용이다: " + record.getClass().getName());
    }
    String connector = text(first(record, HEADER_CONNECTOR), HEADER_CONNECTOR);
    if (!originConnector.equals(connector)) {
      throw new DataException("DLQ 레코드의 원래 커넥터가 '" + connector + "' 다. origin.connector='" + originConnector
          + "' 의 체인으로 넣을 수 없다.");
    }
    String topic = text(first(record, HEADER_TOPIC), HEADER_TOPIC);
    if (topic.isEmpty()) {
      throw new DataException(HEADER_TOPIC + " 가 비어 있다.");
    }
    long partition = number(first(record, HEADER_PARTITION), HEADER_PARTITION);
    if (partition > Integer.MAX_VALUE) {
      throw new DataException(HEADER_PARTITION + " 가 int 범위를 넘는다: " + partition);
    }
    long offset = number(first(record, HEADER_OFFSET), HEADER_OFFSET);

    return (R) new SinkRecord(
        topic,
        (int) partition,
        sink.keySchema(),
        sink.key(),
        sink.valueSchema(),
        sink.value(),
        offset,
        sink.timestamp(),
        sink.timestampType(),
        sink.headers());
  }

  /** 같은 이름의 헤더 중 첫 번째. 없으면 예외. */
  private static Header first(ConnectRecord<?> record, String key) {
    Iterator<Header> it = record.headers().allWithName(key);
    if (it == null || !it.hasNext()) {
      throw new DataException("DLQ 헤더 " + key + " 가 없다. 원래 커넥터에 "
          + "errors.deadletterqueue.context.headers.enable=true 가 있었는지, DLQ 토픽을 읽는지 확인한다.");
    }
    return it.next();
  }

  private static String text(Header header, String key) {
    Object v = header.value();
    if (v instanceof String s) {
      return s;
    }
    if (v instanceof byte[] b) {
      return new String(b, StandardCharsets.UTF_8);
    }
    throw new DataException(key + " 값을 문자열로 읽지 못했다(" + (v == null ? "null" : v.getClass().getSimpleName())
        + "). 재처리 커넥터에 header.converter=org.apache.kafka.connect.storage.StringConverter 를 준다.");
  }

  /** 0 이상의 정수. 문자열·바이트(UTF-8 십진수)·정수 타입을 받는다. */
  private static long number(Header header, String key) {
    Object v = header.value();
    long n;
    if (v instanceof Byte || v instanceof Short || v instanceof Integer || v instanceof Long) {
      n = ((Number) v).longValue();
    } else if (v instanceof String || v instanceof byte[]) {
      String s = text(header, key).trim();
      try {
        n = Long.parseLong(s);
      } catch (NumberFormatException e) {
        throw new DataException(key + " 값이 정수가 아니다: '" + s + "'");
      }
    } else {
      throw new DataException(key + " 값이 정수가 아니다(" + (v == null ? "null" : v.getClass().getSimpleName()) + ").");
    }
    if (n < 0) {
      throw new DataException(key + " 값이 음수다: " + n);
    }
    return n;
  }

  @Override
  public ConfigDef config() {
    return CONFIG_DEF;
  }

  @Override
  public void close() {
    // 상태 없음
  }
}
