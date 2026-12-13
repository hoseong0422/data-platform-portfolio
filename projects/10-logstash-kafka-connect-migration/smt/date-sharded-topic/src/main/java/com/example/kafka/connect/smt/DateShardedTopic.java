package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.transforms.Transformation;

import java.time.DateTimeException;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;
import java.util.Date;
import java.util.Map;

/**
 * 레코드의 시각 필드로 토픽 이름에 날짜 접미사를 붙인다. {@code reward_log} → {@code reward_log_20260915}.
 *
 * <p><b>왜 이게 테이블 라우팅이 되는가</b>: Aiven BigQuery 싱크는 목적지 테이블을 레코드마다
 * {@code record.topic()} 으로 결정한다({@code RecordTableResolver.getRecordTable} → {@code getBaseTableId(record.topic())}).
 * SMT 는 싱크의 {@code put()} 보다 먼저 돌므로, 여기서 바꾼 이름이 곧 테이블 이름이 된다.
 * 커넥터는 테이블 이름에 날짜를 넣는 옵션이 없다 — {@code bigQueryPartitionDecorator} 는
 * {@code table$yyyyMMdd} 파티션 데코레이터이지 샤딩이 아니다.</p>
 *
 * <h2>🔴 날짜는 반드시 레코드에서 뽑는다</h2>
 * 커넥터의 insertId 는 {@code String.format("%s-%d-%d", record.topic(), partition, offset)} 이다
 * ({@code SinkRecordConverter.getRowId}, 실측). 토픽 이름이 바뀌면 insertId 도 바뀐다.
 * 현재 시각(wall clock)으로 접미사를 만들면 <b>재처리 때 다른 테이블에 다른 insertId 로 들어가
 * 중복 방지가 깨진다.</b> 그래서 이 SMT 는 wall clock 옵션을 제공하지 않는다.
 * 폴백인 Kafka 레코드 타임스탬프도 로그에 저장된 값이라 재처리해도 동일하다.
 *
 * <p>설정 예:
 * <pre>
 * transforms=shard
 * transforms.shard.type=com.example.kafka.connect.smt.DateShardedTopic
 * transforms.shard.table.prefix=reward_log
 * transforms.shard.date.field=@timestamp
 * transforms.shard.timezone=UTC
 * </pre>
 *
 * <p>{@code table.prefix} 를 주면 원본 토픽 이름을 무시한다. 서로 다른 토픽
 * ({@code reward_log}/{@code svc_prd_reward}/{@code reward_log_stg})을 <b>한 테이블로 모을 때</b> 쓴다.
 * 비워두면 레코드의 토픽 이름을 그대로 접두사로 쓴다.</p>
 *
 * <h2>🔴 여러 토픽을 합칠 때는 {@code partition.blocks} 를 반드시 준다</h2>
 * 토픽 이름을 같게 만들면 insertId({@code topic-partition-offset})의 토픽 부분도 같아진다.
 * 서로 다른 스트림에서 같은 파티션·같은 오프셋이 오면 insertId 가 충돌하고,
 * <b>BigQuery 는 그중 하나만 남기고 나머지를 조용히 버린다</b>(실측. 응답은 에러 없는 {@code {}}).
 * 게다가 같은 커넥터 안에서는 BigQuery 에 가기도 전에 커넥터의
 * {@code TableWriter} 가 {@code TreeMap<(partition, offset)>} 에 행을 모으면서 하나를 덮어쓴다.
 *
 * <p>SMT 는 {@code kafkaOffset} 은 못 바꾸지만 {@code kafkaPartition} 은 바꿀 수 있다
 * ({@code SinkRecord.newRecord} 시그니처). 그래서 <b>원본 토픽별로 겹치지 않는 파티션 블록</b>을 주어
 * insertId 공간을 분리한다. Connect 의 오프셋 커밋은 SMT 이전의 원본 좌표를 쓰므로
 * ({@code WorkerSinkTask.origOffsets}) 가짜 파티션 번호가 Kafka 로 흘러가지 않는다.
 *
 * <pre>
 * transforms.shard.partition.block.size=1000                                  (기본값)
 * transforms.shard.partition.blocks=reward_log:0,svc_prd_reward:1,reward_log_stg:2   (블록 번호)
 *   새 파티션 = 블록번호 × block.size + 원본 파티션
 *   svc_prd_reward 파티션 0..2  →  1000..1002
 *   reward_log_stg 파티션 0..2  →  2000..2002
 * </pre>
 *
 * "시작값" 이 아니라 "블록 번호 × 폭" 인 이유: 충돌이 없으려면 <b>각 토픽의 파티션 수가 블록 폭보다
 * 작아야</b> 하는데, 시작값만 받으면 그 조건을 아무도 검사하지 않는다. 폭을 명시하면
 * 원본 파티션이 폭 이상일 때 <b>예외로 죽어</b> 조용한 겹침이 불가능해진다.
 *
 * 블록을 줬는데 목록에 없는 토픽이 와도 <b>예외로 죽는다</b>. 조용히 통과시키면 충돌이 되살아나기 때문이다.
 * 이 결론은 legacy {@code insertAll} · upsert/delete 없음 경로에 한한다 — Storage Write API 나
 * upsert 경로는 변환된 partition/offset 을 다르게 쓰므로 따로 검토해야 한다.
 */
public class DateShardedTopic<R extends ConnectRecord<R>> implements Transformation<R> {

  public static final String TABLE_PREFIX_CONFIG = "table.prefix";
  public static final String DATE_FIELD_CONFIG = "date.field";
  public static final String DATE_FORMAT_CONFIG = "date.format";
  public static final String SEPARATOR_CONFIG = "separator";
  public static final String TIMEZONE_CONFIG = "timezone";
  public static final String FALLBACK_CONFIG = "on.missing";
  public static final String PARTITION_BLOCKS_CONFIG = "partition.blocks";
  public static final String PARTITION_BLOCK_SIZE_CONFIG = "partition.block.size";

  /** 필드가 없거나 못 읽을 때의 동작. 둘 다 재처리에 대해 결정론적이다. */
  private static final String FALLBACK_RECORD_TS = "record.timestamp";
  private static final String FALLBACK_FAIL = "fail";

  private static final ConfigDef CONFIG_DEF = new ConfigDef()
      .define(
          TABLE_PREFIX_CONFIG,
          Type.STRING,
          "",
          Importance.HIGH,
          "날짜 앞에 붙일 이름. 비우면 레코드의 토픽 이름을 쓴다. "
              + "여러 토픽을 한 테이블로 모을 때 명시한다.")
      .define(
          DATE_FIELD_CONFIG,
          Type.STRING,
          "@timestamp",
          Importance.HIGH,
          "날짜를 뽑을 값 필드. ISO-8601 문자열 또는 epoch millis 숫자를 받는다.")
      .define(
          DATE_FORMAT_CONFIG,
          Type.STRING,
          "yyyyMMdd",
          Importance.MEDIUM,
          "접미사 형식. java.time.format.DateTimeFormatter 패턴.")
      .define(
          SEPARATOR_CONFIG,
          Type.STRING,
          "_",
          Importance.LOW,
          "접두사와 날짜 사이 구분자.")
      .define(
          TIMEZONE_CONFIG,
          Type.STRING,
          "UTC",
          Importance.HIGH,
          "날짜 경계를 판정할 시간대. BigQuery 의 하루 경계가 UTC 이므로 기본값은 UTC 다.")
      .define(
          FALLBACK_CONFIG,
          Type.STRING,
          FALLBACK_RECORD_TS,
          ConfigDef.ValidString.in(FALLBACK_RECORD_TS, FALLBACK_FAIL),
          Importance.MEDIUM,
          "date.field 가 없거나 파싱되지 않을 때: record.timestamp(카프카 레코드 시각으로 폴백) "
              + "또는 fail(예외). 현재 시각은 지원하지 않는다 — 재처리 결정론이 깨진다.")
      .define(
          PARTITION_BLOCKS_CONFIG,
          Type.STRING,
          "",
          Importance.HIGH,
          "원본 토픽별 블록 번호. `토픽:정수` 쉼표 목록. "
              + "새 partition = 블록번호 × partition.block.size + 원본 partition. "
              + "여러 토픽을 한 테이블로 합칠 때 insertId(topic-partition-offset) 충돌을 막는다. "
              + "비우면 파티션을 건드리지 않는다. 주면 목록에 없는 토픽은 예외다.")
      .define(
          PARTITION_BLOCK_SIZE_CONFIG,
          Type.INT,
          1000,
          ConfigDef.Range.atLeast(1),
          Importance.MEDIUM,
          "블록 하나의 폭. 각 토픽의 파티션 수보다 커야 한다. "
              + "원본 partition 이 이 값 이상이면 블록이 옆 블록과 겹치므로 예외를 던진다.");

  private String tablePrefix;
  private String dateField;
  private String separator;
  private ZoneId zone;
  private DateTimeFormatter formatter;
  private boolean failOnMissing;
  /** 원본 토픽 → 파티션 블록 시작값. 비어 있으면 파티션을 건드리지 않는다. */
  private Map<String, Integer> partitionBlocks = Map.of();
  private int blockSize = 1000;

  @Override
  public void configure(Map<String, ?> configs) {
    var values = CONFIG_DEF.parse(configs);
    tablePrefix = ((String) values.get(TABLE_PREFIX_CONFIG)).trim();
    dateField = ((String) values.get(DATE_FIELD_CONFIG)).trim();
    separator = (String) values.get(SEPARATOR_CONFIG);

    if (dateField.isEmpty()) {
      throw new ConfigException(DATE_FIELD_CONFIG, dateField, "필드 이름이 비어 있다.");
    }

    String tz = (String) values.get(TIMEZONE_CONFIG);
    try {
      zone = ZoneId.of(tz);
    } catch (DateTimeException e) {
      throw new ConfigException(TIMEZONE_CONFIG, tz, "알 수 없는 시간대다.");
    }

    String pattern = (String) values.get(DATE_FORMAT_CONFIG);
    try {
      formatter = DateTimeFormatter.ofPattern(pattern).withZone(zone);
    } catch (IllegalArgumentException e) {
      throw new ConfigException(DATE_FORMAT_CONFIG, pattern, "형식 패턴이 잘못됐다: " + e.getMessage());
    }

    failOnMissing = FALLBACK_FAIL.equals(values.get(FALLBACK_CONFIG));
    partitionBlocks = parseBlocks((String) values.get(PARTITION_BLOCKS_CONFIG));
    blockSize = (Integer) values.get(PARTITION_BLOCK_SIZE_CONFIG);
    // 블록번호 × 폭 이 int 를 넘치면 Math.multiplyExact 가 apply 마다 던진다. 설정 시점에 미리 막는다.
    for (Map.Entry<String, Integer> e : partitionBlocks.entrySet()) {
      if ((long) e.getValue() * blockSize + (blockSize - 1) > Integer.MAX_VALUE) {
        throw new ConfigException(PARTITION_BLOCKS_CONFIG, e.getKey() + ":" + e.getValue(),
            "블록번호 × block.size 가 int 범위를 넘는다");
      }
    }
  }

  /** {@code a:0,b:1,c:2} → {a=0, b=1, c=2}. 중복 토픽·중복 번호·음수·비정수는 설정 오류다. */
  private static Map<String, Integer> parseBlocks(String raw) {
    if (raw == null || raw.isBlank()) {
      return Map.of();
    }
    Map<String, Integer> out = new java.util.LinkedHashMap<>();
    for (String item : raw.split(",")) {
      String it = item.trim();
      if (it.isEmpty()) {
        continue;
      }
      int colon = it.lastIndexOf(':');
      if (colon <= 0 || colon == it.length() - 1) {
        throw new ConfigException(PARTITION_BLOCKS_CONFIG, raw, "'토픽:정수' 형식이 아니다: " + it);
      }
      String topic = it.substring(0, colon).trim();
      int base;
      try {
        base = Integer.parseInt(it.substring(colon + 1).trim());
      } catch (NumberFormatException e) {
        throw new ConfigException(PARTITION_BLOCKS_CONFIG, raw, "블록 번호가 정수가 아니다: " + it);
      }
      if (base < 0) {
        throw new ConfigException(PARTITION_BLOCKS_CONFIG, raw, "블록 번호는 0 이상이어야 한다: " + it);
      }
      if (out.put(topic, base) != null) {
        throw new ConfigException(PARTITION_BLOCKS_CONFIG, raw, "토픽이 중복 선언됐다: " + topic);
      }
    }
    // 블록 번호가 겹치면 블록을 나눈 의미가 없다. 서로 다른 토픽이 같은 번호를 쓰는지 본다.
    if (new java.util.HashSet<>(out.values()).size() != out.size()) {
      throw new ConfigException(PARTITION_BLOCKS_CONFIG, raw, "서로 다른 토픽이 같은 블록 번호를 쓴다");
    }
    return Map.copyOf(out);
  }

  @Override
  public R apply(R record) {
    Instant instant = extractInstant(record);
    String prefix = tablePrefix.isEmpty() ? record.topic() : tablePrefix;
    String newTopic = prefix + separator + formatter.format(instant);

    return record.newRecord(
        newTopic,
        shiftedPartition(record),
        record.keySchema(),
        record.key(),
        record.valueSchema(),
        record.value(),
        record.timestamp(),
        record.headers());
  }

  /**
   * 새 파티션 = 블록번호 × block.size + 원본 파티션. 블록 설정이 없으면 그대로.
   *
   * <p>두 경우에 조용히 통과시키지 않고 죽는다 — 둘 다 insertId 충돌을 되살리기 때문이다:
   * <ul>
   *   <li>목록에 없는 토픽이 온 경우</li>
   *   <li>원본 파티션이 block.size 이상인 경우 (옆 블록과 겹친다. 파티션을 늘렸을 때 여기서 걸린다)</li>
   * </ul>
   */
  private Integer shiftedPartition(R record) {
    if (partitionBlocks.isEmpty()) {
      return record.kafkaPartition();
    }
    Integer block = partitionBlocks.get(record.topic());
    if (block == null) {
      throw new DataException(
          "partition.blocks 에 토픽 '" + record.topic() + "' 이 없다. 합치는 토픽은 전부 선언해야 "
              + "insertId 가 겹치지 않는다. 선언된 토픽: " + partitionBlocks.keySet());
    }
    Integer p = record.kafkaPartition();
    if (p == null) {
      throw new DataException("레코드에 파티션이 없어 블록을 적용할 수 없다: " + record.topic());
    }
    if (p >= blockSize) {
      throw new DataException(
          "토픽 '" + record.topic() + "' 의 파티션 " + p + " 이 partition.block.size=" + blockSize
              + " 이상이다. 옆 블록과 insertId 가 겹치므로 block.size 를 파티션 수보다 크게 올려야 한다.");
    }
    return block * blockSize + p;
  }

  private Instant extractInstant(R record) {
    Instant fromField = toInstant(readField(record.value()));
    if (fromField != null) {
      return fromField;
    }
    if (failOnMissing) {
      throw new DataException(
          "레코드에서 '" + dateField + "' 를 시각으로 읽지 못했다. "
              + "on.missing=record.timestamp 로 두면 카프카 레코드 시각을 쓴다.");
    }
    Long ts = record.timestamp();
    if (ts == null) {
      throw new DataException(
          "'" + dateField + "' 도 없고 카프카 레코드 타임스탬프도 없다. 날짜를 정할 수 없다.");
    }
    return Instant.ofEpochMilli(ts);
  }

  private Object readField(Object value) {
    if (value instanceof Map<?, ?> map) {
      return map.get(dateField);
    }
    if (value instanceof Struct struct) {
      // 선언되지 않은 필드를 Struct.get 으로 읽으면 DataException 이 난다. 스키마를 먼저 본다.
      return struct.schema().field(dateField) == null ? null : struct.get(dateField);
    }
    return null;
  }

  /** ISO-8601 문자열(오프셋/Z, 나노초 허용), epoch millis 숫자, java.util.Date 를 받는다. */
  private static Instant toInstant(Object raw) {
    if (raw == null) {
      return null;
    }
    if (raw instanceof Date date) {
      return date.toInstant();
    }
    if (raw instanceof Number number) {
      return Instant.ofEpochMilli(number.longValue());
    }
    if (raw instanceof String s) {
      String trimmed = s.trim();
      if (trimmed.isEmpty()) {
        return null;
      }
      try {
        return Instant.parse(trimmed);
      } catch (DateTimeException ignored) {
        // "2026-09-14T16:33:20.176+09:00" 처럼 오프셋이 붙은 형태
      }
      try {
        return OffsetDateTime.parse(trimmed).toInstant();
      } catch (DateTimeException ignored) {
        // 숫자 문자열로 온 epoch millis
      }
      try {
        return Instant.ofEpochMilli(Long.parseLong(trimmed));
      } catch (NumberFormatException ignored) {
        return null;
      }
    }
    return null;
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
