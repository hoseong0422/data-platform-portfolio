package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.errors.DataException;
import org.apache.kafka.connect.transforms.Transformation;

import java.math.BigDecimal;
import java.math.BigInteger;
import java.util.ArrayList;
import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.regex.Pattern;

/**
 * 점 표기 중첩 경로의 값이 비어 있으면 기본값을 넣고, 그 뒤 값을 정수로 바꾼다.
 * 기본값을 빼면 값이 있을 때만 정수 또는 불리언으로 바꾼다(아래 "기본값 없이 변환만").
 * Logstash 의 아래 두 단계를 <b>같은 결과</b>가 나오게 재현한다(service-a applog):
 *
 * <pre>
 * if ![app] or ![app][sdk_version_code] {
 *   mutate { add_field => { "[app][sdk_version_code]" => 1 } }
 * }
 * mutate { convert => { "[app][sdk_version_code]" => "integer" } }
 * </pre>
 *
 * 아래 규칙은 logstash-filter-mutate 3.5.7(Logstash 8.9.1 번들) 소스와, 공식 이미지 logstash:8.9.1 에
 * 위 필터를 그대로 넣고 입력 50개를 돌린 출력으로 정했다(2026-11-12). 테스트가 그 표를 단언한다.
 *
 * <h2>1단계: 기본값 ({@code default})</h2>
 * Logstash 조건 {@code ![a][b]} 는 값이 없거나 {@code null}·{@code false}·빈 문자열이면 참이다({@code 0} 은 거짓).
 * 그때 {@code add_field} 는 {@code Decorators.add_fields} 로 동작한다 — 키가 없으면 기본값(문자열)을 넣고,
 * 키가 있으면 {@code Array(기존값) << 기본값} 으로 <b>배열을 만든다</b>.
 * <ul>
 *   <li>키 없음 → {@code "1"}. 중간 객체가 없으면 빈 객체를 만든다({@code app} 없음 → {@code app: {sdk_version_code: "1"}})</li>
 *   <li>{@code null} → {@code ["1"]}, {@code false} → {@code [false, "1"]}, {@code ""} → {@code ["", "1"]}</li>
 *   <li>중간 값이 객체가 아닌 스칼라·{@code null}·{@code false}(예: {@code app: "foo"}) → Logstash 는 set 이 실패해
 *       {@code tags} 에 {@code _mutate_error} 를 붙이고 값은 그대로 둔다. 같게 한다</li>
 *   <li>중간 값이 배열 → Logstash 는 아무것도 하지 않는다(태그도 없음). 같게 한다</li>
 * </ul>
 *
 * <h2>2단계: 정수 변환 ({@code convert=integer})</h2>
 * 설정 키가 {@code type} 이 아닌 이유: {@code transforms.<별칭>.type} 은 Connect 가 클래스 이름으로 쓴다.
 * {@code mutate.rb} 의 {@code convert}/{@code convert_integer} 와 같다:
 * <ul>
 *   <li>키 없음·{@code null}·객체 → 그대로. 배열 → 원소마다 변환({@code null} 원소는 그대로)</li>
 *   <li>{@code true}/{@code false} → 1/0. 정수 → 그대로. 실수 → 0 쪽으로 버림({@code 4.7}→4, {@code -4.7}→-4)</li>
 *   <li>문자열 → {@code ,} 를 지우고 Ruby {@code String#to_i}: 앞 공백 무시, 부호 하나, {@code 0d} 접두,
 *       숫자 사이 밑줄 하나 허용, 처음 나오는 숫자 아닌 글자에서 멈춤, 숫자가 없으면 0
 *       ({@code "4.7"}→4, {@code "12abc"}→12, {@code "abc"}→0, {@code "1,234"}→1234, {@code "0x1A"}→0)</li>
 *   <li>변환할 수 없는 원소(배열 안의 객체 등) → Logstash 는 예외를 잡아 {@code _mutate_error} 를 붙이고
 *       값을 바꾸지 않는다. 같게 한다</li>
 *   <li>결과는 {@code Long}. ⚠️ long 범위를 넘으면 <b>원값을 그대로 둔다</b> — Logstash 는 Bignum 을 쓰지만
 *       ES {@code long} 매핑이 거부하므로 맞출 의미가 없다(유일하게 Logstash 와 다른 지점)</li>
 * </ul>
 *
 * <h2>기본값 없이 변환만 ({@code default} 생략)</h2>
 * {@code default} 를 빼면 Logstash 의 아래 한 단계와 같다(svc-admin admin api, logstash-host-03 7.10.2):
 *
 * <pre>
 * if [trace][additional_infos][hash][enable] {
 *   mutate { convert => { "[trace][additional_infos][hash][enable]" => "boolean" } }
 * }
 * </pre>
 *
 * 규칙은 logstash-filter-mutate 3.5.0(Logstash 7.10.2 번들) 소스와, 공식 이미지 logstash:7.10.2 에 운영 conf 의 filter 를
 * 그대로 넣고 돌린 출력으로 정했다(2026-11-19). 테스트가 그 표를 단언한다.
 * <ul>
 *   <li>값이 없으면 아무것도 넣지 않는다. 경로 중간이 없거나 객체가 아니면(스칼라·{@code null}·배열) 그대로 둔다(태그 없음)</li>
 *   <li>조건 {@code if [f]} 가 거짓인 값 — {@code null}·{@code false}·{@code ""}·<b>문자열 {@code "false"}</b> — 은 바꾸지 않는다</li>
 *   <li>객체는 그대로, 배열은 원소마다({@code null} 원소는 그대로)</li>
 * </ul>
 * 실수로 {@code default} 를 빠뜨린 설정이 조용히 이 모드가 되지 않게, 이때는 {@code convert} 를 반드시 적는다.
 *
 * <h2>불리언 변환 ({@code convert=boolean}, {@code default} 없을 때만)</h2>
 * {@code mutate.rb} 의 {@code convert_boolean} 과 같다 — 값을 Ruby {@code to_s} 로 바꿔 정규식에 맞춘다:
 * <ul>
 *   <li>{@code /^(true|t|yes|y|1|1.0)$/i} 에 맞으면 {@code true}, 빈 문자열이거나 {@code /^(false|f|no|n|0|0.0)$/i} 에 맞으면 {@code false},
 *       둘 다 아니면 <b>그대로</b>(Logstash 는 경고 로그만 남기고 태그를 붙이지 않는다)</li>
 *   <li>정수 {@code 1}/{@code 0} → {@code true}/{@code false}. 다른 정수({@code 2}, {@code -1})는 그대로</li>
 *   <li>실수 {@code 1.0}/{@code 0.0} → {@code true}/{@code false}({@code to_s} 가 {@code "1.0"}/{@code "0.0"}). {@code -0.0}·{@code 1.5} 는 그대로</li>
 *   <li>문자열은 대소문자 무시({@code "TRUE"}, {@code "No"}), Ruby 정규식이라 {@code ^}·{@code $} 가 <b>줄 단위</b>
 *       ({@code "abc\n1"} → true, {@code "1\n0"} → true — 참 패턴을 먼저 본다), {@code .} 은 아무 글자({@code "1x0"} → true).
 *       {@code "1.00"}·{@code " 1"}·{@code "on"}·{@code "2"} 는 그대로</li>
 * </ul>
 * {@code default} 와 함께 쓰는 것은 막았다: 기본값 단계의 "비었음" 판정이 문자열 {@code "false"} 를 Logstash 와 다르게 본다(아래 주의).
 *
 * <p>⚠️ 기본값 단계({@code default} 있음)는 문자열 {@code "false"} 를 값이 있다고 본다. Logstash 7.10.2·8.9.1 조건식은 거짓으로 본다
 * (8.9.1 실행: {@code "false"} → {@code [0, 1]}, 이 SMT → {@code 0}). service-a 운영 값에는 없어서 기존 동작을 그대로 두었다.
 *
 * <h2>값 타입</h2>
 * <ul>
 *   <li>{@code Map}(schemaless JSON): 지원. 원본은 바꾸지 않고 경로 위의 객체만 복사한다(키 순서 유지)</li>
 *   <li>{@code null}(tombstone), Map 이 아닌 값: 그대로 통과</li>
 *   <li>{@code Struct}: <b>지원하지 않는다 — 예외.</b> 필드를 넣으려면 스키마를 바꿔야 한다
 *       ({@code LogstashTimestamp} 와 같은 이유). {@code FixedSchemaJson} 과 쓰면 이 SMT 를 앞에 둔다</li>
 * </ul>
 * 같은 레코드를 다시 처리하면 같은 값이 나오고, 결과에 다시 적용해도 그대로다(멱등).
 *
 * <p>설정 예 (service-a applog):
 * <pre>
 * transforms=ts,sdkVersion,shard
 * transforms.sdkVersion.type=com.example.kafka.connect.smt.FieldDefault$Value
 * transforms.sdkVersion.field=app.sdk_version_code
 * transforms.sdkVersion.default=1
 * transforms.sdkVersion.convert=integer
 * </pre>
 *
 * <p>설정 예 (svc-admin admin api — 필드마다 별칭 하나, prd·stg 커넥터 둘 다):
 * <pre>
 * transforms=ts,hashEnable,paramsEnable,ver,shard
 * transforms.hashEnable.type=com.example.kafka.connect.smt.FieldDefault$Value
 * transforms.hashEnable.field=trace.additional_infos.hash.enable
 * transforms.hashEnable.convert=boolean
 * transforms.paramsEnable.type=com.example.kafka.connect.smt.FieldDefault$Value
 * transforms.paramsEnable.field=trace.params.enable
 * transforms.paramsEnable.convert=boolean
 * </pre>
 */
public abstract class FieldDefault<R extends ConnectRecord<R>> implements Transformation<R> {

  public static final String FIELD_CONFIG = "field";
  public static final String DEFAULT_CONFIG = "default";
  public static final String CONVERT_CONFIG = "convert";

  public static final String TYPE_INTEGER = "integer";
  public static final String TYPE_BOOLEAN = "boolean";

  /** logstash-filter-mutate {@code tag_on_failure} 기본값. */
  public static final String FAILURE_TAG = "_mutate_error";
  public static final String TAGS_FIELD = "tags";

  private static final BigInteger LONG_MIN = BigInteger.valueOf(Long.MIN_VALUE);
  private static final BigInteger LONG_MAX = BigInteger.valueOf(Long.MAX_VALUE);

  /**
   * logstash-filter-mutate 3.5.0 {@code TRUE_REGEX}/{@code FALSE_REGEX}. Ruby 정규식과 같게: {@code ^}·{@code $} 는 줄 단위
   * (줄 끝은 {@code \n} 만 — {@code \r} 은 아니다), {@code .} 은 {@code \n} 을 뺀 아무 글자, 대소문자는 유니코드로 무시
   * ({@code "yeſ"} 도 참 — 7.10.2 실행으로 확인).
   */
  private static final int RUBY_FLAGS =
      Pattern.CASE_INSENSITIVE | Pattern.UNICODE_CASE | Pattern.MULTILINE | Pattern.UNIX_LINES;
  private static final Pattern TRUE_REGEX = Pattern.compile("^(true|t|yes|y|1|1.0)$", RUBY_FLAGS);
  private static final Pattern FALSE_REGEX = Pattern.compile("^(false|f|no|n|0|0.0)$", RUBY_FLAGS);

  private static final ConfigDef CONFIG_DEF = new ConfigDef()
      .define(
          FIELD_CONFIG,
          Type.STRING,
          ConfigDef.NO_DEFAULT_VALUE,
          Importance.HIGH,
          "대상 경로. 점으로 중첩을 나타낸다(예: app.sdk_version_code). 이름에 점이 든 키는 가리킬 수 없다.")
      .define(
          DEFAULT_CONFIG,
          Type.STRING,
          null,
          Importance.HIGH,
          "값이 없거나 null·false·빈 문자열일 때 넣을 값(문자열로 넣고 convert 로 변환한다 — Logstash add_field 와 같다). "
              + "빼면 기본값 없이 값이 참일 때만 변환한다(Logstash if [f] { mutate convert }) — 이때 convert 를 반드시 적는다.")
      .define(
          CONVERT_CONFIG,
          Type.STRING,
          TYPE_INTEGER,
          ConfigDef.ValidString.in(TYPE_INTEGER, TYPE_BOOLEAN),
          Importance.MEDIUM,
          "값을 바꿀 타입(Logstash mutate convert 규칙). integer | boolean. boolean 은 default 없이만 쓴다.");

  private List<String> path;
  /** {@code null} 이면 기본값 없이 변환만 한다. */
  private String defaultValue;
  private String convertType;

  @Override
  public void configure(Map<String, ?> configs) {
    var values = CONFIG_DEF.parse(configs);
    String field = ((String) values.get(FIELD_CONFIG)).trim();
    if (field.isEmpty()) {
      throw new ConfigException(FIELD_CONFIG, field, "경로가 비어 있다.");
    }
    List<String> segments = List.of(field.split("\\.", -1));
    for (String s : segments) {
      if (s.isEmpty()) {
        throw new ConfigException(FIELD_CONFIG, field, "빈 경로 조각이 있다(점이 연속되거나 앞뒤에 있다).");
      }
    }
    path = segments;
    defaultValue = (String) values.get(DEFAULT_CONFIG);
    convertType = (String) values.get(CONVERT_CONFIG);
    if (defaultValue == null) {
      if (!configs.containsKey(CONVERT_CONFIG)) {
        throw new ConfigException(DEFAULT_CONFIG, null,
            "default 가 없다. 기본값 없이 변환만 하려면 convert 를 적는다(default 를 빠뜨린 실수를 막으려고 필수로 했다).");
      }
    } else {
      if (defaultValue.isEmpty()) {
        throw new ConfigException(DEFAULT_CONFIG, defaultValue, "기본값이 비어 있다.");
      }
      if (TYPE_BOOLEAN.equals(convertType)) {
        throw new ConfigException(CONVERT_CONFIG, convertType,
            "boolean 은 default 없이만 쓴다. 기본값 단계가 문자열 \"false\" 를 Logstash 와 다르게 본다.");
      }
    }
  }

  @Override
  public R apply(R record) {
    Object value = record.value();
    if (value == null) {
      return record; // tombstone
    }
    if (value instanceof Struct) {
      throw new DataException(
          "FieldDefault 는 Struct 값을 지원하지 않는다(schemaless JSON Map 만). "
              + "FixedSchemaJson 과 함께 쓰면 이 SMT 를 앞에 둔다.");
    }
    if (!(value instanceof Map<?, ?> map)) {
      return record;
    }
    return defaultValue == null ? convertIfTruthy(record, map) : addDefaultAndConvert(record, map);
  }

  /**
   * {@code if [f] { mutate { convert => ... } }}. 값이 없거나 거짓이면 레코드를 그대로 돌려준다.
   * 바꿀 때만 경로 위의 객체를 복사한다.
   */
  private R convertIfTruthy(R record, Map<?, ?> map) {
    Object current = map;
    for (String key : path) {
      if (!(current instanceof Map<?, ?> m) || !m.containsKey(key)) {
        return record; // Logstash: 경로 중간이 없거나 객체가 아니면 [f] 는 nil — 조건 거짓
      }
      current = m.get(key);
    }
    if (isLogstashFalsy(current) || current instanceof Map<?, ?>) {
      return record; // 조건 거짓 / Hash 는 convert 가 건너뛴다
    }

    Object converted;
    if (current instanceof List<?> list) {
      List<Object> out = new ArrayList<>(list.size());
      for (Object v : list) {
        if (v == null) {
          out.add(null);
          continue;
        }
        Object c = convertOne(v);
        if (c == FAILED) {
          return tagged(record, map);
        }
        out.add(c);
      }
      converted = out;
    } else {
      converted = convertOne(current);
      if (converted == FAILED) {
        return tagged(record, map);
      }
      if (converted == current) {
        return record; // 바꿀 수 없는 값(Logstash 는 경고만) — 그대로
      }
    }

    Map<String, Object> root = copy(map);
    Map<String, Object> parent = root;
    for (int i = 0; i < path.size() - 1; i++) {
      Map<String, Object> next = copy((Map<?, ?>) parent.get(path.get(i)));
      parent.put(path.get(i), next);
      parent = next;
    }
    parent.put(path.get(path.size() - 1), converted);
    return newRecord(record, root);
  }

  private Object convertOne(Object v) {
    return TYPE_BOOLEAN.equals(convertType) ? toBoolean(v) : toInteger(v);
  }

  private R tagged(R record, Map<?, ?> map) {
    Map<String, Object> root = copy(map);
    root.put(TAGS_FIELD, withTag(root.get(TAGS_FIELD)));
    return newRecord(record, root);
  }

  /** 기존 동작(1단계 add_field + 2단계 convert => integer). */
  private R addDefaultAndConvert(R record, Map<?, ?> map) {
    Map<String, Object> root = copy(map);
    // 경로를 따라 내려가며 객체를 복사해 바꿔 끼운다. 원본 Map 은 건드리지 않는다.
    Map<String, Object> parent = root;
    for (int i = 0; i < path.size() - 1; i++) {
      String key = path.get(i);
      Object child = parent.get(key);
      Map<String, Object> next;
      if (!parent.containsKey(key)) {
        next = new LinkedHashMap<>();
      } else if (child instanceof Map<?, ?> m) {
        next = copy(m);
      } else if (child instanceof List<?>) {
        return record; // Logstash: 배열 중간 경로는 조용히 무시
      } else {
        // Logstash: 스칼라·null 위에 set 이 실패해 _mutate_error. 두 번째 mutate 의 convert 는 키가 없어 건너뛴다.
        root.put(TAGS_FIELD, withTag(root.get(TAGS_FIELD)));
        return newRecord(record, root);
      }
      parent.put(key, next);
      parent = next;
    }

    String leaf = path.get(path.size() - 1);

    // 1단계: add_field
    if (!parent.containsKey(leaf)) {
      parent.put(leaf, defaultValue);
    } else {
      Object current = parent.get(leaf);
      if (isFalsy(current)) {
        List<Object> list = new ArrayList<>();
        if (current != null) {
          list.add(current); // Ruby Array(nil) == [], Array(x) == [x]
        }
        list.add(defaultValue);
        parent.put(leaf, list);
      }
    }

    // 2단계: convert => integer
    Object current = parent.get(leaf);
    if (current instanceof List<?> list) {
      List<Object> converted = new ArrayList<>(list.size());
      for (Object v : list) {
        if (v == null) {
          converted.add(null);
          continue;
        }
        Object c = toInteger(v);
        if (c == FAILED) {
          root.put(TAGS_FIELD, withTag(root.get(TAGS_FIELD)));
          return newRecord(record, root);
        }
        converted.add(c);
      }
      parent.put(leaf, converted);
    } else if (current != null && !(current instanceof Map<?, ?>)) {
      Object c = toInteger(current);
      if (c == FAILED) {
        root.put(TAGS_FIELD, withTag(root.get(TAGS_FIELD)));
      } else {
        parent.put(leaf, c);
      }
    }
    return newRecord(record, root);
  }

  /**
   * 기본값 단계의 "비었음": 없음(null), false, 빈 문자열. 숫자 0 과 빈 배열·객체는 참이다(8.9.1 실측).
   * ⚠️ Logstash 조건식은 문자열 {@code "false"} 도 거짓으로 본다 — 여기서는 기존 동작을 바꾸지 않으려고 빠져 있다.
   */
  private static boolean isFalsy(Object v) {
    return v == null || Boolean.FALSE.equals(v) || "".equals(v);
  }

  /** Logstash 조건식 {@code if [f]} 가 거짓인 값: null, false, 빈 문자열, 문자열 "false"(7.10.2·8.9.1 실행으로 확인). */
  private static boolean isLogstashFalsy(Object v) {
    return v == null || Boolean.FALSE.equals(v) || "".equals(v) || "false".equals(v);
  }

  /**
   * logstash-filter-mutate 3.5.0 {@code convert_boolean}: {@code value.to_s} 가 참 패턴이면 true, 비었거나 거짓 패턴이면 false,
   * 아니면 원값을 그대로 돌려준다(같은 객체 — 호출한 쪽이 "안 바뀜" 을 알 수 있다).
   * Ruby {@code to_s}: 정수는 10진, 실수는 {@code 1.0}/{@code 0.0}/{@code -0.0} 처럼 소수점 한 자리, 배열·객체는 한 줄 표기라 어느 패턴에도 맞지 않는다.
   */
  static Object toBoolean(Object v) {
    if (v instanceof Boolean) {
      return v;
    }
    if (v instanceof String s) {
      if (TRUE_REGEX.matcher(s).find()) {
        return Boolean.TRUE;
      }
      if (s.isEmpty() || FALSE_REGEX.matcher(s).find()) {
        return Boolean.FALSE;
      }
      return v;
    }
    if (v instanceof Byte || v instanceof Short || v instanceof Integer || v instanceof Long) {
      long n = ((Number) v).longValue();
      return n == 1 ? Boolean.TRUE : n == 0 ? Boolean.FALSE : v;
    }
    if (v instanceof BigInteger bi) {
      return bi.equals(BigInteger.ONE) ? Boolean.TRUE : bi.signum() == 0 ? Boolean.FALSE : v;
    }
    if (v instanceof Double || v instanceof Float || v instanceof BigDecimal) {
      double d = ((Number) v).doubleValue();
      if (d == 1.0) {
        return Boolean.TRUE; // "1.0"
      }
      if (Double.compare(d, 0.0) == 0) {
        return Boolean.FALSE; // "0.0". -0.0 은 "-0.0" 이라 그대로
      }
      return v;
    }
    return v; // 배열·객체 등
  }

  /** {@link #toInteger} 가 Logstash 에서 예외가 났을 값에 돌려준다. */
  private static final Object FAILED = new Object();

  /**
   * logstash-filter-mutate 3.5.7 {@code convert_integer}:
   * {@code true→1, false→0, 문자열이 아니면 value.to_i, 문자열이면 value.tr(",", "").to_i}.
   * long 범위를 넘으면 원값을 돌려준다.
   */
  static Object toInteger(Object v) {
    if (v instanceof Boolean b) {
      return b ? 1L : 0L;
    }
    BigInteger n;
    if (v instanceof String s) {
      n = rubyToI(s.replace(",", ""));
    } else if (v instanceof Byte || v instanceof Short || v instanceof Integer || v instanceof Long) {
      return ((Number) v).longValue();
    } else if (v instanceof BigInteger bi) {
      n = bi;
    } else if (v instanceof BigDecimal bd) {
      n = bd.toBigInteger(); // 0 쪽으로 버림 — Ruby Float#to_i 와 같다
    } else if (v instanceof Double || v instanceof Float) {
      double d = ((Number) v).doubleValue();
      if (Double.isNaN(d) || Double.isInfinite(d)) {
        return FAILED; // Ruby: FloatDomainError
      }
      n = new BigDecimal(d).toBigInteger();
    } else {
      return FAILED; // Hash·기타 객체: Ruby NoMethodError(to_i)
    }
    if (n.compareTo(LONG_MIN) < 0 || n.compareTo(LONG_MAX) > 0) {
      return v; // Logstash 는 Bignum. ES long 이 거부하므로 원값 유지
    }
    return n.longValue();
  }

  /**
   * Ruby(JRuby 9.x) {@code String#to_i}(10진) 와 같다 — logstash:8.9.1 번들 JRuby 로 확인:
   * 앞의 ASCII 공백({@code " \t\n\v\f\r"}) 무시, 부호 하나, {@code 0d}/{@code 0D} 접두(뒤에 숫자가 올 때),
   * 숫자 사이의 밑줄 하나 허용, 그 밖의 글자에서 멈춤, 숫자가 없으면 0.
   */
  static BigInteger rubyToI(String s) {
    int i = 0;
    int n = s.length();
    while (i < n && " \t\n\u000B\f\r".indexOf(s.charAt(i)) >= 0) {
      i++;
    }
    boolean negative = false;
    if (i < n && (s.charAt(i) == '+' || s.charAt(i) == '-')) {
      negative = s.charAt(i) == '-';
      i++;
    }
    if (i + 2 < n && s.charAt(i) == '0' && (s.charAt(i + 1) == 'd' || s.charAt(i + 1) == 'D')
        && isAsciiDigit(s.charAt(i + 2))) {
      i += 2;
    }
    StringBuilder digits = new StringBuilder();
    while (i < n) {
      char c = s.charAt(i);
      if (isAsciiDigit(c)) {
        digits.append(c);
        i++;
      } else if (c == '_' && digits.length() > 0 && i + 1 < n && isAsciiDigit(s.charAt(i + 1))) {
        i++;
      } else {
        break;
      }
    }
    if (digits.length() == 0) {
      return BigInteger.ZERO;
    }
    BigInteger result = new BigInteger(digits.toString());
    return negative ? result.negate() : result;
  }

  private static boolean isAsciiDigit(char c) {
    return c >= '0' && c <= '9';
  }

  private static Map<String, Object> copy(Map<?, ?> map) {
    Map<String, Object> out = new LinkedHashMap<>(map.size() + 2);
    for (Map.Entry<?, ?> e : map.entrySet()) {
      out.put(String.valueOf(e.getKey()), e.getValue());
    }
    return out;
  }

  /** Logstash {@code Event.tag} 와 같게: 없으면 [tag], 문자열이면 [s, tag], 목록이면 중복 없이 추가. */
  private static Object withTag(Object tags) {
    List<Object> list = new ArrayList<>();
    if (tags instanceof Collection<?> c) {
      list.addAll(c);
    } else if (tags != null) {
      list.add(tags);
    }
    if (!list.contains(FAILURE_TAG)) {
      list.add(FAILURE_TAG);
    }
    return list;
  }

  private R newRecord(R record, Map<String, Object> value) {
    return record.newRecord(
        record.topic(),
        record.kafkaPartition(),
        record.keySchema(),
        record.key(),
        record.valueSchema(),
        value,
        record.timestamp(),
        record.headers());
  }

  @Override
  public ConfigDef config() {
    return CONFIG_DEF;
  }

  @Override
  public void close() {
    // 상태 없음
  }

  /** value 에 적용한다. key 변환은 제공하지 않는다. */
  public static class Value<R extends ConnectRecord<R>> extends FieldDefault<R> {
  }
}
