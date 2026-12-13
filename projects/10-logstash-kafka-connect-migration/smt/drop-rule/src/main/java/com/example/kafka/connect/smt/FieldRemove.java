package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.transforms.Transformation;

import java.util.ArrayList;
import java.util.Collections;
import java.util.IdentityHashMap;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * 점 표기 중첩 경로의 필드를 지운다. 표준 {@code ReplaceField} 는 최상위 필드만 지운다(Kafka 3.9.1 의 표준 SMT 중 중첩 경로를
 * 받는 것은 {@code ExtractField} 뿐). ES 매핑 충돌에서 "이벤트는 살리고 충돌 필드만 버리는" 데 쓴다.
 *
 * <p>조건은 Connect 의 {@code transforms.<별칭>.predicate} 로 건다(KIP-585). 이 SMT 는 조건을 따로 갖지 않는다 —
 * Connect 가 predicate 가 참(또는 {@code negate} 로 거짓)일 때만 부르므로, 불렸을 때 지우는 것 = 실제 드랍이다.
 *
 * <pre>
 * transforms=rmPushBool,...
 * transforms.rmPushBool.type=com.example.kafka.connect.smt.FieldRemove$Value
 * transforms.rmPushBool.predicate=pushIsBoolean
 * transforms.rmPushBool.fields=trace.params.push
 * transforms.rmPushBool.rule.name=app_log-push-boolean
 * </pre>
 *
 * <h2>설정</h2>
 * <ul>
 *   <li>{@code fields} — 지울 경로 목록(쉼표). 점으로 중첩을 나타낸다({@code trace.params.push}). 이름에 점이 든 키는 가리킬 수 없다.</li>
 *   <li>{@code rule.name} — 드랍 로그의 규칙 이름(필수). {@code log.interval.ms} — 로그 간격(기본 60000). 형식은 {@link DropLog}.</li>
 * </ul>
 *
 * <h2>동작</h2>
 * <ul>
 *   <li>경로의 키가 있으면 값과 상관없이({@code null} 포함) 지운다. 없으면, 또는 중간이 객체가 아니면(스칼라·{@code null}·배열)
 *       아무것도 하지 않는다. 배열 원소 안은 지우지 않는다.</li>
 *   <li>지운 뒤 부모 객체가 비어도 <b>남긴다</b>({@code "params":{}}). 규칙이 가리키지 않은 키를 지우지 않기 위해서다.
 *       ES 에서 빈 객체는 필드를 만들지 않아 매핑에 영향이 없다.</li>
 *   <li>지운 경로가 하나라도 있으면 드랍 로그에 센다(지운 경로만 {@code paths} 에). 하나도 없으면 레코드를 그대로 돌려주고 세지 않는다.</li>
 *   <li>원본 Map 은 바꾸지 않는다. 바뀌는 경로 위의 객체만 복사한다(키 순서 유지). 다시 적용해도 결과가 같다(멱등).</li>
 *   <li>tombstone({@code null}), Map 이 아닌 값 → 그대로 통과. {@code Struct} → <b>예외</b>(필드를 지우려면 스키마를 바꿔야 한다.
 *       {@code FieldDefault}·{@code LogstashTimestamp} 와 같은 관례).</li>
 * </ul>
 */
public abstract class FieldRemove<R extends ConnectRecord<R>> implements Transformation<R> {

  public static final String FIELDS_CONFIG = "fields";

  private static final ConfigDef CONFIG_DEF = DropLog.define(new ConfigDef()
      .define(
          FIELDS_CONFIG,
          Type.LIST,
          ConfigDef.NO_DEFAULT_VALUE,
          Importance.HIGH,
          "지울 경로 목록. 점으로 중첩을 나타낸다(예: trace.params.push). 이름에 점이 든 키는 가리킬 수 없다."));

  private List<String> fields = List.of();
  private List<String[]> paths = List.of();
  private DropLog dropLog;

  @Override
  public void configure(Map<String, ?> configs) {
    Map<String, Object> parsed = CONFIG_DEF.parse(configs);
    List<?> raw = (List<?>) parsed.get(FIELDS_CONFIG);
    Set<String> unique = new LinkedHashSet<>();
    List<String[]> split = new ArrayList<>();
    for (Object o : raw) {
      String field = String.valueOf(o).trim();
      String[] segments = field.split("\\.", -1);
      for (String s : segments) {
        if (s.isEmpty()) {
          throw new ConfigException(FIELDS_CONFIG, raw, "빈 경로 조각이 있다(빈 항목, 점이 연속되거나 앞뒤에 있다): '" + field + "'");
        }
      }
      if (!unique.add(field)) {
        throw new ConfigException(FIELDS_CONFIG, raw, "경로가 중복된다: " + field);
      }
      split.add(segments);
    }
    if (split.isEmpty()) {
      throw new ConfigException(FIELDS_CONFIG, raw, "경로가 하나 이상 있어야 한다.");
    }
    fields = List.copyOf(unique);
    paths = List.copyOf(split);
    dropLog = new DropLog(DropLog.KIND_FIELD, DropLog.ruleName(parsed), (Long) parsed.get(DropLog.LOG_INTERVAL_CONFIG));
  }

  @Override
  public R apply(R record) {
    Object value = record.value();
    if (value == null) {
      return record; // tombstone
    }
    if (value instanceof Struct) {
      throw new DataException("FieldRemove 는 Struct 값을 지원하지 않는다(schemaless JSON Map 만). "
          + "FixedSchemaJson 과 함께 쓰면 이 SMT 를 앞에 둔다.");
    }
    if (!(value instanceof Map<?, ?> original)) {
      return record;
    }

    Map<String, Object> root = null;
    // 이번 레코드에서 새로 만든 복사본. 여러 경로가 같은 부모를 지나도 한 번만 복사한다.
    Set<Object> copies = Collections.newSetFromMap(new IdentityHashMap<>());
    List<String> removed = new ArrayList<>();
    for (int p = 0; p < paths.size(); p++) {
      String[] path = paths.get(p);
      // 앞 경로를 지운 결과 기준으로 본다(fields=a.b,a.b.c 면 a.b 를 지운 뒤 a.b.c 는 없다).
      if (!present(root == null ? original : root, path)) {
        continue;
      }
      if (root == null) {
        root = copy(original);
        copies.add(root);
      }
      Map<String, Object> cur = root;
      for (int i = 0; i < path.length - 1; i++) {
        Map<?, ?> child = (Map<?, ?>) cur.get(path[i]);
        if (!copies.contains(child)) {
          Map<String, Object> c = copy(child);
          copies.add(c);
          cur.put(path[i], c);
          cur = c;
        } else {
          @SuppressWarnings("unchecked")
          Map<String, Object> c = (Map<String, Object>) child;
          cur = c;
        }
      }
      cur.remove(path[path.length - 1]);
      removed.add(fields.get(p));
    }
    if (root == null) {
      return record;
    }
    dropLog.dropped(record, removed);
    return record.newRecord(
        record.topic(),
        record.kafkaPartition(),
        record.keySchema(),
        record.key(),
        record.valueSchema(),
        root,
        record.timestamp(),
        record.headers());
  }

  /** 경로 끝의 키가 있는가. 중간은 모두 Map 이어야 한다. */
  private static boolean present(Map<?, ?> root, String[] path) {
    Map<?, ?> cur = root;
    for (int i = 0; i < path.length - 1; i++) {
      if (!(cur.get(path[i]) instanceof Map<?, ?> next)) {
        return false;
      }
      cur = next;
    }
    return cur.containsKey(path[path.length - 1]);
  }

  @SuppressWarnings("unchecked")
  private static Map<String, Object> copy(Map<?, ?> m) {
    return new LinkedHashMap<>((Map<String, Object>) m);
  }

  DropLog dropLog() {
    return dropLog;
  }

  @Override
  public ConfigDef config() {
    return CONFIG_DEF;
  }

  @Override
  public void close() {
    if (dropLog != null) {
      dropLog.flush();
    }
  }

  @Override
  public String toString() {
    return "FieldRemove{fields=" + fields + ", rule=" + (dropLog == null ? "?" : dropLog.rule()) + "}";
  }

  /** value 에 적용한다. key 변환은 제공하지 않는다. */
  public static class Value<R extends ConnectRecord<R>> extends FieldRemove<R> {
  }
}
