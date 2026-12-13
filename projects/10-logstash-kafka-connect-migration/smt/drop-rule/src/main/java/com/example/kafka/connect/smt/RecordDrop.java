package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.transforms.Transformation;

import java.util.List;
import java.util.Map;

/**
 * 레코드를 버린다. 표준 {@link org.apache.kafka.connect.transforms.Filter} 와 같고, 버린 건수를 {@link DropLog} 로 남긴다
 * (표준 {@code Filter} 는 아무 로그도 남기지 않는다).
 *
 * <p>조건은 Connect 의 {@code transforms.<별칭>.predicate} 로 건다(KIP-585). Connect 는 {@code negate ^ predicate.test(r)} 가
 * 참일 때만 이 변환을 부른다({@code TransformationStage}, Kafka 3.9.1). 그래서 "이 변환이 불렸다 = 실제로 버렸다" 가 항상 맞다
 * — {@code negate} 를 쓰든, 같은 predicate 를 여러 변환이 쓰든 상관없다. 로그를 Predicate 에서 남기면 이 둘이 깨진다.
 *
 * <pre>
 * transforms=dropPushBool,...
 * transforms.dropPushBool.type=com.example.kafka.connect.smt.RecordDrop
 * transforms.dropPushBool.predicate=pushIsBoolean
 * transforms.dropPushBool.rule.name=app_log-push-boolean
 * predicates=pushIsBoolean
 * predicates.pushIsBoolean.type=com.example.kafka.connect.smt.FieldCondition
 * predicates.pushIsBoolean.conditions=push
 * predicates.pushIsBoolean.conditions.push.field=trace.params.push
 * predicates.pushIsBoolean.conditions.push.op=type
 * predicates.pushIsBoolean.conditions.push.value=boolean
 * </pre>
 *
 * 🔴 {@code predicate} 를 빼먹으면 <b>모든 레코드를 버린다</b>(표준 {@code Filter} 와 같다). Connect 가 {@code predicate} 키를
 * 변환 설정에서 빼고 넘겨서 이 클래스는 predicate 가 있는지 알 수 없다. 배포 전에 커넥터 설정을 확인한다.
 *
 * <p>설정: {@code rule.name}(필수), {@code log.interval.ms}(기본 60000). 로그 형식은 {@link DropLog}.
 */
public class RecordDrop<R extends ConnectRecord<R>> implements Transformation<R> {

  private static final ConfigDef CONFIG_DEF = DropLog.define(new ConfigDef());

  private DropLog dropLog;

  @Override
  public void configure(Map<String, ?> configs) {
    Map<String, Object> parsed = CONFIG_DEF.parse(configs);
    dropLog = new DropLog(DropLog.KIND_RECORD, DropLog.ruleName(parsed), (Long) parsed.get(DropLog.LOG_INTERVAL_CONFIG));
  }

  @Override
  public R apply(R record) {
    dropLog.dropped(record, List.of());
    return null;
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
    return "RecordDrop{rule=" + (dropLog == null ? "?" : dropLog.rule()) + "}";
  }
}
