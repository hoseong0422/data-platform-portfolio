package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.sink.SinkRecord;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.slf4j.MDC;

import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.concurrent.TimeUnit;
import java.util.function.LongSupplier;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 드랍 로그. {@link RecordDrop}·{@link FieldRemove} 가 버린 건수를 워커 로그로 남긴다 — 워커에는 JMX 수집 경로가 없어
 * ClickStack({@code otel_logs})에서 로그로 센다.
 *
 * <h2>한 줄의 모양 (고정 — ClickStack 쿼리가 기댄다)</h2>
 * 로거 {@value #LOGGER_NAME}, 레벨 INFO, 메시지:
 * <pre>
 * org-drop kind=field rule=app_log-push-boolean connector=app_log-es task=0 topic=app_log partition=3 count=12 offset.min=100 offset.max=250 paths=trace.params.push
 * </pre>
 * <ul>
 *   <li>{@code kind} — {@code record}(레코드를 버림) | {@code field}(필드만 지움)</li>
 *   <li>{@code rule} — 설정 {@code rule.name}. 공백 없는 {@code [A-Za-z0-9_.-]+}</li>
 *   <li>{@code connector}·{@code task} — Connect 가 태스크 스레드에 넣는 MDC {@code connector.context}({@code [<커넥터>|task-N] })
 *       에서 읽는다. 없으면 {@code -}. 워커 로그 패턴이 MDC 를 찍지 않아도 메시지 안에 남는다</li>
 *   <li>{@code topic}·{@code partition}·{@code offset.*} — Kafka 원본 좌표({@code SinkRecord#originalTopic()} 등).
 *       앞 SMT 가 토픽 이름을 바꿔도(예: {@code DateShardedTopic}) 원본이 찍힌다</li>
 *   <li>{@code count} — 이 줄이 대표하는 드랍 건수. <b>집계는 줄 수가 아니라 {@code count} 의 합</b>으로 한다</li>
 *   <li>{@code paths} — {@code field} 일 때 실제로 지운 경로(쉼표), {@code record} 는 {@code -}</li>
 * </ul>
 *
 * <h2>양 — 토픽·파티션별 주기 집계</h2>
 * 레코드마다 한 줄이면 대량 규칙(하루 수백만 건)이 로그를 폭증시킨다. 그래서 (규칙 인스턴스, 토픽, 파티션)마다:
 * <ul>
 *   <li>마지막 줄 이후 {@code log.interval.ms}(기본 60000)가 지났으면 이번 드랍을 포함한 누적을 <b>바로</b> 찍는다.
 *       그래서 드문 드랍(첫 드랍 포함)은 생기자마자 한 줄씩 나오고, 잦은 드랍은 파티션마다 주기당 한 줄이 된다</li>
 *   <li>드랍이 생길 때 다른 파티션의 밀린 누적도 주기가 지났으면 함께 찍는다</li>
 *   <li>태스크가 멈출 때({@code close()}) 남은 누적을 모두 찍는다. Connect 는 태스크 스레드(MDC 유지)에서 close 한다</li>
 *   <li>{@code log.interval.ms=0} 이면 드랍마다 한 줄({@code count=1}, 정확한 offset)</li>
 * </ul>
 * 남는 한계: 드랍이 멈추면 마지막 주기의 누적은 다음 드랍이나 태스크 종료 때 찍힌다. 프로세스가 강제 종료(OOMKilled 등)되면
 * 찍지 못한 누적(최대 한 주기)을 잃는다. 재처리(리밸런스·재시작 뒤 같은 오프셋을 다시 읽음)하면 다시 센다 — at-least-once.
 *
 * <p>로그를 찍는 쪽은 태스크 스레드 하나다(Connect 는 태스크마다 변환 인스턴스를 따로 만든다). 그래도 메서드는 동기화한다.
 */
final class DropLog {

  static final String LOGGER_NAME = "com.example.kafka.connect.smt.DropLog";
  /** ClickStack 쿼리가 기대는 고정 문구. 바꾸면 쿼리·알림을 같이 바꾼다. */
  static final String PHRASE = "org-drop";

  static final String RULE_NAME_CONFIG = "rule.name";
  static final String LOG_INTERVAL_CONFIG = "log.interval.ms";
  static final long DEFAULT_INTERVAL_MS = 60_000L;

  static final String KIND_RECORD = "record";
  static final String KIND_FIELD = "field";

  private static final Pattern RULE_NAME = Pattern.compile("[A-Za-z0-9_.-]+");
  /** Kafka {@code LoggingContext.prefixFor}: {@code [<커넥터>|task-<N>] }, 오프셋 스레드는 {@code [<커넥터>|task-<N>|offsets] }. */
  private static final Pattern CONNECTOR_CONTEXT = Pattern.compile("^\\[([^|\\]]+)\\|task-(\\d+)");
  static final String MDC_CONNECTOR_CONTEXT = "connector.context";

  private static final Logger LOG = LoggerFactory.getLogger(LOGGER_NAME);

  static ConfigDef define(ConfigDef def) {
    return def
        .define(
            RULE_NAME_CONFIG,
            Type.STRING,
            ConfigDef.NO_DEFAULT_VALUE,
            Importance.HIGH,
            "드랍 로그의 rule= 값. ClickStack 에서 규칙별로 셀 때 쓴다. 공백 없는 [A-Za-z0-9_.-]+. "
                + "커넥터 이름은 MDC 로 따로 남으므로 넣지 않아도 된다.")
        .define(
            LOG_INTERVAL_CONFIG,
            Type.LONG,
            DEFAULT_INTERVAL_MS,
            ConfigDef.Range.atLeast(0),
            Importance.LOW,
            "토픽·파티션별 드랍 로그 최소 간격(ms). 0 이면 드랍마다 한 줄.");
  }

  static String ruleName(Map<String, Object> parsed) {
    String rule = Objects.toString(parsed.get(RULE_NAME_CONFIG), "").trim();
    if (!RULE_NAME.matcher(rule).matches()) {
      throw new ConfigException(RULE_NAME_CONFIG, rule, "공백 없는 [A-Za-z0-9_.-]+ 여야 한다(로그 집계 키).");
    }
    return rule;
  }

  private record Key(String topic, Integer partition) {
  }

  private static final class Window {
    long count;
    long minOffset = Long.MAX_VALUE;
    long maxOffset = Long.MIN_VALUE;
    final Set<String> paths = new LinkedHashSet<>();
    boolean everEmitted;
    long lastEmitNanos;

    void add(long offset, Collection<String> removed) {
      count++;
      if (offset >= 0) {
        minOffset = Math.min(minOffset, offset);
        maxOffset = Math.max(maxOffset, offset);
      }
      paths.addAll(removed);
    }

    void reset(long now) {
      count = 0;
      minOffset = Long.MAX_VALUE;
      maxOffset = Long.MIN_VALUE;
      paths.clear();
      everEmitted = true;
      lastEmitNanos = now;
    }
  }

  private final String kind;
  private final String rule;
  private final long intervalNanos;
  private LongSupplier nanoClock = System::nanoTime;
  private final Map<Key, Window> windows = new LinkedHashMap<>();

  DropLog(String kind, String rule, long intervalMs) {
    this.kind = kind;
    this.rule = rule;
    this.intervalNanos = TimeUnit.MILLISECONDS.toNanos(intervalMs);
  }

  /** 테스트용. */
  void nanoClock(LongSupplier clock) {
    this.nanoClock = clock;
  }

  String rule() {
    return rule;
  }

  long intervalMs() {
    return TimeUnit.NANOSECONDS.toMillis(intervalNanos);
  }

  /** 레코드 하나를 버렸다(또는 그 레코드에서 {@code removedPaths} 를 지웠다). */
  synchronized void dropped(ConnectRecord<?> record, Collection<String> removedPaths) {
    long now = nanoClock.getAsLong();
    Key key;
    long offset;
    if (record instanceof SinkRecord sr) {
      key = new Key(sr.originalTopic(), sr.originalKafkaPartition());
      offset = sr.originalKafkaOffset();
    } else {
      key = new Key(record.topic(), record.kafkaPartition());
      offset = -1;
    }
    windows.computeIfAbsent(key, k -> new Window()).add(offset, removedPaths);
    for (Map.Entry<Key, Window> e : windows.entrySet()) {
      Window w = e.getValue();
      if (w.count > 0 && (intervalNanos == 0 || !w.everEmitted || now - w.lastEmitNanos >= intervalNanos)) {
        emit(e.getKey(), w, now);
      }
    }
  }

  /** 남은 누적을 모두 찍는다. 변환의 {@code close()} 에서 부른다. */
  synchronized void flush() {
    long now = nanoClock.getAsLong();
    for (Map.Entry<Key, Window> e : windows.entrySet()) {
      if (e.getValue().count > 0) {
        emit(e.getKey(), e.getValue(), now);
      }
    }
  }

  private void emit(Key key, Window w, long now) {
    String connector = "-";
    String task = "-";
    String ctx = MDC.get(MDC_CONNECTOR_CONTEXT);
    if (ctx != null) {
      Matcher m = CONNECTOR_CONTEXT.matcher(ctx);
      if (m.find()) {
        connector = m.group(1);
        task = m.group(2);
      }
    }
    String paths = w.paths.isEmpty() ? "-" : String.join(",", w.paths);
    String min = w.minOffset == Long.MAX_VALUE ? "-" : Long.toString(w.minOffset);
    String max = w.maxOffset == Long.MIN_VALUE ? "-" : Long.toString(w.maxOffset);
    LOG.info(PHRASE + " kind=" + kind + " rule=" + rule + " connector=" + connector + " task=" + task
        + " topic=" + (key.topic() == null ? "-" : key.topic())
        + " partition=" + (key.partition() == null ? "-" : key.partition())
        + " count=" + w.count + " offset.min=" + min + " offset.max=" + max + " paths=" + paths);
    w.reset(now);
  }
}
