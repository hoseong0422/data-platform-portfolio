package com.example.kafka.connect.smt;

import org.apache.kafka.common.config.ConfigDef;
import org.apache.kafka.common.config.ConfigDef.Importance;
import org.apache.kafka.common.config.ConfigDef.Type;
import org.apache.kafka.common.config.ConfigException;
import org.apache.kafka.connect.connector.ConnectRecord;
import org.apache.kafka.connect.data.Field;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.transforms.predicates.Predicate;

import java.math.BigInteger;
import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.EnumSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;
import java.util.regex.PatternSyntaxException;

/**
 * 필드 값 조건이 <b>모두</b> 참이면 {@code true}. 표준 {@link org.apache.kafka.connect.transforms.Filter} 와 함께 써서
 * Logstash 의 {@code if 조건 { drop {} }} 를 대체한다.
 *
 * <pre>
 * transforms=dropImageLoad,...
 * transforms.dropImageLoad.type=org.apache.kafka.connect.transforms.Filter
 * transforms.dropImageLoad.predicate=imageLoad10269
 * predicates=imageLoad10269
 * predicates.imageLoad10269.type=com.example.kafka.connect.smt.FieldCondition
 * predicates.imageLoad10269.conditions=version,name
 * predicates.imageLoad10269.conditions.version.field=app.version_code
 * predicates.imageLoad10269.conditions.version.op=equals
 * predicates.imageLoad10269.conditions.version.value=10269
 * predicates.imageLoad10269.conditions.version.value.type=integer
 * predicates.imageLoad10269.conditions.name.field=name
 * predicates.imageLoad10269.conditions.name.op=regex
 * predicates.imageLoad10269.conditions.name.value=image_load::
 * </pre>
 *
 * <h2>설정</h2>
 * <ul>
 *   <li>{@code conditions} — 조건 별칭 목록. 전부 참이어야 한다(AND). {@code Filter} 는 predicate 를 하나만 받으므로
 *       묶음은 이 안에서 한다. OR 은 {@code Filter} 를 여러 개 두면 된다(하나라도 버리면 버려진다).</li>
 *   <li>{@code conditions.<별칭>.field} — 점 표기 경로({@code app.version_code} = Logstash {@code [app][version_code]}).</li>
 *   <li>{@code conditions.<별칭>.op} — {@code missing} | {@code exists} | {@code equals} | {@code regex} | {@code contains}
 *       | {@code type}.</li>
 *   <li>{@code conditions.<별칭>.value} — {@code equals}·{@code regex}·{@code contains}·{@code type} 에 필수. 앞뒤 공백을 지우지 않는다
 *       ({@code type} 만 쉼표로 나눠 앞뒤 공백을 지운다).</li>
 *   <li>{@code conditions.<별칭>.value.type} — {@code string} | {@code integer}. {@code equals} 에는 <b>필수</b>
 *       (Logstash 는 {@code == 10269} 와 {@code == "10269"} 가 서로 다른 조건이라 기본값을 두지 않는다),
 *       {@code contains} 는 기본 {@code string}.</li>
 * </ul>
 * 모르는 {@code conditions.*} 키, 목록에 없는 별칭, 연산에 맞지 않는 키는 {@code ConfigException} 이다 —
 * 오타가 "조건이 조용히 안 걸리는" 상태로 남지 않게 한다.
 *
 * <h2>연산 — Logstash 7.10.2·8.9.1 조건식과 같은 결과</h2>
 * 규칙은 두 공식 이미지에 같은 입력 134건 × 조건 32개를 돌린 결과로 정했다(두 버전 출력이 전부 같다).
 * 표는 테스트 리소스 {@code logstash-7.10.2-8.9.1-conditions.jsonl}, 파이프라인은 {@code logstash-conditions.conf}.
 * <ul>
 *   <li>{@code missing}({@code ![f]}) — 키 없음, {@code null}, {@code false}, 빈 문자열 {@code ""}, <b>문자열 {@code "false"}</b> 이면 참.
 *       {@code 0}, {@code 0.0}, {@code " "}, {@code "False"}, 빈 배열, 빈 객체는 "있음" 이다.</li>
 *   <li>{@code exists}({@code [f]}) — {@code missing} 의 반대.</li>
 *   <li>{@code equals}({@code ==}) — {@code integer}: 값이 정수이고 같을 때만 참({@code 10269.0}, {@code "10269"}, {@code [10269]} 는 거짓).
 *       {@code string}: 값이 문자열이고 완전히 같을 때만 참(숫자 {@code 10269} 는 {@code "10269"} 와 다르다).</li>
 *   <li>{@code regex}({@code =~}) — 값이 문자열이고 패턴이 <b>어딘가에</b> 맞으면 참. 문자열이 아니면(숫자, 배열 포함) 거짓.
 *       {@code ^}·{@code $} 는 Ruby 처럼 줄 단위로 맞고(MULTILINE) {@code .} 은 개행에 맞지 않는다.</li>
 *   <li>{@code contains}({@code "x" in [f]}) — 값이 문자열이면 부분 문자열, 배열이면 <b>원소와 완전히 같을 때</b> 참.
 *       {@code integer} 는 배열의 정수 원소와만 비교한다(문자열·스칼라 숫자는 거짓). 객체(키)·숫자·{@code null} 은 거짓.</li>
 * </ul>
 *
 * <h2>{@code type} — 값의 타입 (Logstash 에 없는 연산, ES 매핑 충돌 판정용)</h2>
 * {@code value} 에 타입 이름을 쉼표로 나열한다. 값의 타입이 그중 <b>하나라도</b> 맞으면 참이다(예: {@code value=boolean}).
 * 워커의 {@code JsonConverter}({@code schemas.enable=false})가 만드는 Java 값과의 대응:
 * <table>
 *   <tr><th>이름</th><th>JSON</th><th>Java 값</th></tr>
 *   <tr><td>{@code boolean}</td><td>{@code true} {@code false}</td><td>{@code Boolean}</td></tr>
 *   <tr><td>{@code integer}</td><td>소수점·지수가 없는 숫자({@code 1}, {@code -3})</td><td>{@code Long}({@code Byte}·{@code Short}·{@code Integer}·{@code BigInteger} 포함)</td></tr>
 *   <tr><td>{@code float}</td><td>소수점·지수가 있는 숫자({@code 1.0}, {@code 1e3})</td><td>{@code Double}({@code Float}·{@code BigDecimal} 포함)</td></tr>
 *   <tr><td>{@code number}</td><td>숫자 전부</td><td>{@code integer} ∪ {@code float}</td></tr>
 *   <tr><td>{@code string}</td><td>문자열</td><td>{@code String}</td></tr>
 *   <tr><td>{@code object}</td><td>객체</td><td>{@code Map}, {@code Struct}</td></tr>
 *   <tr><td>{@code array}</td><td>배열</td><td>{@code List}</td></tr>
 *   <tr><td>{@code null}</td><td>{@code null}(키는 있음)</td><td>{@code null}</td></tr>
 * </table>
 * 키가 <b>없으면</b> 어떤 타입과도 맞지 않는다(거짓). 즉 {@code null} 은 "키가 있고 값이 null" 만이다 — 여기만 "없음" 과
 * {@code null} 을 구분한다({@code missing} 은 둘 다 참). 경로 중간이 없거나 객체·배열이 아니면 "없음" 이다.
 * Struct 의 {@code BYTES}·논리 타입 {@code Date}/{@code Timestamp} 처럼 위 표에 없는 Java 값은 어떤 이름과도 맞지 않는다.
 *
 * 경로 중간이 객체가 아니면(스칼라·{@code null}) 값은 "없음" 이다. 배열이면 Logstash 처럼 숫자 조각을 인덱스로 읽는다
 * ({@code a.0}, 음수는 뒤에서부터). 이름에 점이 들어 있는 키({@code "a.b"})는 가리킬 수 없다 — Logstash {@code [a][b]} 도 그 키를 보지 않는다.
 *
 * <h2>Logstash 와 다를 수 있는 곳</h2>
 * <ul>
 *   <li>정규식은 Java 문법이다({@code java.util.regex}). Ruby 와 뜻이 다른 표기(예: {@code \h} — Ruby 는 16진 숫자, Java 는 가로 공백)는 피한다.</li>
 *   <li>tombstone({@code null} 값), Map·Struct 가 아닌 값 → {@code false}(통과). {@code TimestampNotToday} 와 같은 관례다 —
 *       판정할 수 없는 레코드는 버리지 않고 뒤 단계(싱크의 {@code behavior.on.null.values} 등)가 정하게 한다.</li>
 *   <li>{@code Struct} → 읽기만 하므로 지원한다. 스키마에 필드가 없으면 "없음".</li>
 * </ul>
 * 예외를 던지지 않는다. 레코드 값만 보고 판정한다 — 시각·난수·외부 상태를 읽지 않으므로 재처리해도 같은 결과다.
 */
public class FieldCondition<R extends ConnectRecord<R>> implements Predicate<R> {

  public static final String CONDITIONS_CONFIG = "conditions";
  private static final String PREFIX = CONDITIONS_CONFIG + ".";
  private static final String FIELD = "field";
  private static final String OP = "op";
  private static final String VALUE = "value";
  private static final String VALUE_TYPE = "value.type";
  private static final Set<String> SUFFIXES = Set.of(FIELD, OP, VALUE, VALUE_TYPE);

  private static final ConfigDef CONFIG_DEF = new ConfigDef()
      .define(
          CONDITIONS_CONFIG,
          Type.LIST,
          ConfigDef.NO_DEFAULT_VALUE,
          Importance.HIGH,
          "조건 별칭 목록. 전부 참이면 true(AND). 조건마다 conditions.<별칭>.field / .op "
              + "(missing|exists|equals|regex|contains|type) / .value / .value.type(string|integer) 를 둔다.");

  enum Op { MISSING, EXISTS, EQUALS, REGEX, CONTAINS, TYPE }

  /** {@code op=type} 의 {@code value} 에 쓰는 이름. 표는 클래스 문서. */
  enum ValueType {
    BOOLEAN, INTEGER, FLOAT, NUMBER, STRING, OBJECT, ARRAY, NULL;

    boolean matches(Object v) {
      return switch (this) {
        case BOOLEAN -> v instanceof Boolean;
        case INTEGER -> isInteger(v);
        case FLOAT -> isFloat(v);
        case NUMBER -> isInteger(v) || isFloat(v);
        case STRING -> v instanceof String;
        case OBJECT -> v instanceof Map || v instanceof Struct;
        case ARRAY -> v instanceof List;
        case NULL -> v == null;
      };
    }

    private static boolean isInteger(Object v) {
      return v instanceof Long || v instanceof Integer || v instanceof Short || v instanceof Byte || v instanceof BigInteger;
    }

    private static boolean isFloat(Object v) {
      return v instanceof Double || v instanceof Float || v instanceof BigDecimal;
    }
  }

  /** {@code text}·{@code number}·{@code pattern}·{@code types} 중 연산에 맞는 하나만 쓴다. */
  record Condition(String alias, String[] path, Op op, String text, Long number, Pattern pattern, Set<ValueType> types) {

    Condition(String alias, String[] path, Op op, String text, Long number, Pattern pattern) {
      this(alias, path, op, text, number, pattern, null);
    }

    boolean test(Object root) {
      if (op == Op.TYPE) {
        return typeMatches(find(root, path));
      }
      Object v = lookup(root, path);
      return switch (op) {
        case MISSING -> !truthy(v);
        case EXISTS -> truthy(v);
        case EQUALS -> number != null ? integerEquals(v, number) : text.equals(v);
        case REGEX -> v instanceof String s && pattern.matcher(s).find();
        case CONTAINS -> contains(v);
        case TYPE -> throw new IllegalStateException(); // 위에서 처리
      };
    }

    private boolean typeMatches(Object present) {
      if (present == ABSENT) {
        return false; // 키가 없으면 타입도 없다
      }
      for (ValueType t : types) {
        if (t.matches(present)) {
          return true;
        }
      }
      return false;
    }

    private boolean contains(Object v) {
      if (v instanceof List<?> list) {
        for (Object e : list) {
          if (number != null ? integerEquals(e, number) : text.equals(e)) {
            return true;
          }
        }
        return false;
      }
      return number == null && v instanceof String s && s.contains(text);
    }
  }

  private List<Condition> conditions = List.of();

  @Override
  public void configure(Map<String, ?> configs) {
    List<String> aliases = CONFIG_DEF.parse(configs).get(CONDITIONS_CONFIG) instanceof List<?> l
        ? l.stream().map(a -> String.valueOf(a).trim()).toList()
        : List.of();
    if (aliases.isEmpty()) {
      throw new ConfigException(CONDITIONS_CONFIG, aliases, "조건이 하나 이상 있어야 한다.");
    }
    Set<String> unique = new LinkedHashSet<>();
    for (String alias : aliases) {
      if (alias.isEmpty() || alias.contains(".")) {
        throw new ConfigException(CONDITIONS_CONFIG, aliases, "별칭은 비어 있거나 점을 포함할 수 없다: '" + alias + "'");
      }
      if (!unique.add(alias)) {
        throw new ConfigException(CONDITIONS_CONFIG, aliases, "별칭이 중복된다: " + alias);
      }
    }
    // 오타 방지: conditions.* 아래의 모든 키는 "알려진 별칭 + 알려진 접미사" 여야 한다.
    for (String key : configs.keySet()) {
      if (!key.startsWith(PREFIX)) {
        continue;
      }
      String rest = key.substring(PREFIX.length());
      int dot = rest.indexOf('.');
      String alias = dot < 0 ? rest : rest.substring(0, dot);
      String suffix = dot < 0 ? "" : rest.substring(dot + 1);
      if (!unique.contains(alias)) {
        throw new ConfigException(key, configs.get(key), "conditions 목록에 없는 별칭이다: " + alias);
      }
      if (!SUFFIXES.contains(suffix)) {
        throw new ConfigException(key, configs.get(key), "모르는 키다. field / op / value / value.type 만 쓴다.");
      }
    }
    List<Condition> parsed = new ArrayList<>();
    for (String alias : aliases) {
      parsed.add(parse(alias, configs));
    }
    conditions = List.copyOf(parsed);
  }

  private static Condition parse(String alias, Map<String, ?> configs) {
    String base = PREFIX + alias + ".";
    String fieldKey = base + FIELD;
    String field = text(configs, fieldKey);
    if (field == null || field.trim().isEmpty()) {
      throw new ConfigException(fieldKey, field, "필드 경로가 필요하다.");
    }
    String[] path = field.trim().split("\\.", -1);
    for (String segment : path) {
      if (segment.isEmpty()) {
        throw new ConfigException(fieldKey, field, "경로에 빈 조각이 있다.");
      }
    }

    String opKey = base + OP;
    String opRaw = text(configs, opKey);
    Op op;
    try {
      op = Op.valueOf(opRaw == null ? "" : opRaw.trim().toUpperCase(Locale.ROOT));
    } catch (IllegalArgumentException e) {
      throw new ConfigException(opKey, opRaw, "missing | exists | equals | regex | contains | type 중 하나여야 한다.");
    }

    String valueKey = base + VALUE;
    String typeKey = base + VALUE_TYPE;
    String value = text(configs, valueKey);
    String typeRaw = text(configs, typeKey);
    String type = typeRaw == null ? null : typeRaw.trim().toLowerCase(Locale.ROOT);
    if (type != null && !type.equals("string") && !type.equals("integer")) {
      throw new ConfigException(typeKey, typeRaw, "string | integer 중 하나여야 한다.");
    }

    switch (op) {
      case MISSING, EXISTS -> {
        if (value != null || type != null) {
          throw new ConfigException(value != null ? valueKey : typeKey, value != null ? value : typeRaw,
              "missing / exists 는 value 를 받지 않는다.");
        }
        return new Condition(alias, path, op, null, null, null);
      }
      case REGEX -> {
        if (type != null) {
          throw new ConfigException(typeKey, typeRaw, "regex 는 value.type 을 받지 않는다(문자열만 본다).");
        }
        if (value == null || value.isEmpty()) {
          throw new ConfigException(valueKey, value, "정규식이 필요하다.");
        }
        try {
          // Ruby(Logstash) 정규식은 ^ $ 가 항상 줄 단위다 — 실행으로 확인.
          return new Condition(alias, path, op, null, null, Pattern.compile(value, Pattern.MULTILINE));
        } catch (PatternSyntaxException e) {
          throw new ConfigException(valueKey, value, "정규식을 해석할 수 없다: " + e.getDescription());
        }
      }
      case TYPE -> {
        if (type != null) {
          throw new ConfigException(typeKey, typeRaw, "type 은 value.type 을 받지 않는다. 타입 이름은 value 에 쓴다.");
        }
        if (value == null || value.trim().isEmpty()) {
          throw new ConfigException(valueKey, value,
              "type 은 value 에 타입 이름이 필요하다(boolean|integer|float|number|string|object|array|null, 쉼표로 여럿).");
        }
        Set<ValueType> types = EnumSet.noneOf(ValueType.class);
        for (String name : value.split(",", -1)) {
          try {
            types.add(ValueType.valueOf(name.trim().toUpperCase(Locale.ROOT)));
          } catch (IllegalArgumentException e) {
            throw new ConfigException(valueKey, value,
                "모르는 타입 이름이다: '" + name.trim() + "'. boolean|integer|float|number|string|object|array|null 중에서 쓴다.");
          }
        }
        return new Condition(alias, path, op, null, null, null, Set.copyOf(types));
      }
      case EQUALS -> {
        if (value == null) {
          throw new ConfigException(valueKey, null, "equals 는 value 가 필요하다.");
        }
        if (type == null) {
          throw new ConfigException(typeKey, null,
              "equals 는 value.type(string | integer)이 필요하다. Logstash 의 == 10269 와 == \"10269\" 는 다른 조건이다.");
        }
        return typed(alias, path, op, valueKey, value, type);
      }
      default -> { // CONTAINS
        if (value == null || value.isEmpty()) {
          throw new ConfigException(valueKey, value, "contains 는 비어 있지 않은 value 가 필요하다.");
        }
        return typed(alias, path, op, valueKey, value, type == null ? "string" : type);
      }
    }
  }

  private static Condition typed(String alias, String[] path, Op op, String valueKey, String value, String type) {
    if (type.equals("string")) {
      return new Condition(alias, path, op, value, null, null);
    }
    try {
      return new Condition(alias, path, op, null, Long.parseLong(value.trim()), null);
    } catch (NumberFormatException e) {
      throw new ConfigException(valueKey, value, "value.type=integer 인데 정수(long 범위)가 아니다.");
    }
  }

  private static String text(Map<String, ?> configs, String key) {
    Object v = configs.get(key);
    return v == null ? null : v.toString();
  }

  @Override
  public boolean test(R record) {
    Object value = record.value();
    if (!(value instanceof Map) && !(value instanceof Struct)) {
      return false; // tombstone, 문자열·배열 등 → 통과
    }
    for (Condition c : conditions) {
      if (!c.test(value)) {
        return false;
      }
    }
    return true;
  }

  /** {@link #find} 가 "키 없음" 에 돌려주는 표시. {@code null} 값과 구분하려고 둔다. */
  static final Object ABSENT = new Object();

  /** 없으면 {@code null}. Logstash 조건식도 "키 없음" 과 {@code null} 을 구분하지 않는다. */
  static Object lookup(Object root, String[] path) {
    Object v = find(root, path);
    return v == ABSENT ? null : v;
  }

  /** 없으면 {@link #ABSENT}, 키가 있고 값이 null 이면 {@code null}. */
  static Object find(Object root, String[] path) {
    Object cur = root;
    for (String segment : path) {
      if (cur instanceof Map<?, ?> map) {
        cur = map.get(segment);
        if (cur == null && !map.containsKey(segment)) {
          return ABSENT;
        }
      } else if (cur instanceof Struct struct) {
        Field f = struct.schema().field(segment);
        if (f == null) {
          return ABSENT;
        }
        cur = struct.get(f);
      } else if (cur instanceof List<?> list) {
        cur = element(list, segment);
      } else {
        return ABSENT; // 스칼라·null 아래로는 내려갈 수 없다
      }
    }
    return cur;
  }

  /** Logstash 필드 참조처럼 숫자 조각만 인덱스로 읽는다. 음수는 뒤에서부터. 범위 밖이면 {@link #ABSENT}. */
  private static Object element(List<?> list, String segment) {
    int i;
    try {
      i = Integer.parseInt(segment);
    } catch (NumberFormatException e) {
      return ABSENT;
    }
    if (i < 0) {
      i += list.size();
    }
    return i >= 0 && i < list.size() ? list.get(i) : ABSENT;
  }

  /** Logstash 조건식의 참/거짓: null, false, "", "false" 만 거짓. */
  static boolean truthy(Object v) {
    if (v == null || Boolean.FALSE.equals(v)) {
      return false;
    }
    return !(v instanceof String s) || !(s.isEmpty() || s.equals("false"));
  }

  /** 정수 타입일 때만 같다. 실수 10269.0 은 Logstash 에서도 10269 와 같지 않다. */
  static boolean integerEquals(Object v, long expected) {
    if (v instanceof Long || v instanceof Integer || v instanceof Short || v instanceof Byte) {
      return ((Number) v).longValue() == expected;
    }
    return v instanceof BigInteger big && big.bitLength() < Long.SIZE && big.longValue() == expected;
  }

  @Override
  public ConfigDef config() {
    return CONFIG_DEF;
  }

  @Override
  public void close() {
    // 상태 없음
  }

  @Override
  public String toString() {
    StringBuilder sb = new StringBuilder("FieldCondition{");
    for (int i = 0; i < conditions.size(); i++) {
      Condition c = conditions.get(i);
      sb.append(i == 0 ? "" : " AND ").append(String.join(".", c.path())).append(' ').append(c.op().name().toLowerCase(Locale.ROOT));
      if (c.number() != null) {
        sb.append(' ').append(c.number());
      } else if (c.text() != null) {
        sb.append(" \"").append(c.text()).append('"');
      } else if (c.pattern() != null) {
        sb.append(" /").append(c.pattern().pattern()).append('/');
      } else if (c.types() != null) {
        sb.append(' ').append(c.types().stream().map(t -> t.name().toLowerCase(Locale.ROOT)).sorted().toList());
      }
    }
    return sb.append('}').toString();
  }
}
