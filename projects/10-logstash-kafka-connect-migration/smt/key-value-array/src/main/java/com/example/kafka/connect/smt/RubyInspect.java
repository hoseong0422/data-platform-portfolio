package com.example.kafka.connect.smt;

import java.math.BigDecimal;
import java.util.Iterator;
import java.util.List;
import java.util.Map;

/**
 * Ruby(JRuby) {@code Hash#to_s} / {@code Array#to_s} 와 같은 문자열을 만든다.
 *
 * <p>Logstash ruby 필터가 중첩 값을 {@code v.to_s} 로 넣었기 때문에 기존 산출물에는
 * {@code {"name"=>"Chrome", "version"=>"156.0"}} 같은 값이 있다. 같은 값이 나와야 하류가 안 깨진다.</p>
 *
 * <p>Ruby 3.1 (Logstash 8.x 의 JRuby 9.4) 기준이다. Ruby 3.4 는 {@code "k" => v} 로 공백이 생기지만
 * Logstash 가 쓰는 버전이 아니다.</p>
 */
final class RubyInspect {

  private RubyInspect() {
  }

  static String toS(Object v) {
    StringBuilder sb = new StringBuilder();
    inspect(v, sb);
    return sb.toString();
  }

  private static void inspect(Object v, StringBuilder sb) {
    if (v == null) {
      sb.append("nil");
    } else if (v instanceof String) {
      string((String) v, sb);
    } else if (v instanceof Boolean) {
      sb.append(v);
    } else if (v instanceof Double || v instanceof Float) {
      sb.append(rubyFloat(((Number) v).doubleValue()));
    } else if (v instanceof BigDecimal && ((BigDecimal) v).scale() > 0) {
      sb.append(rubyFloat(((BigDecimal) v).doubleValue()));
    } else if (v instanceof Number) {
      sb.append(v);
    } else if (v instanceof Map<?, ?>) {
      sb.append('{');
      Iterator<? extends Map.Entry<?, ?>> it = ((Map<?, ?>) v).entrySet().iterator();
      while (it.hasNext()) {
        Map.Entry<?, ?> e = it.next();
        inspect(e.getKey(), sb);
        sb.append("=>");
        inspect(e.getValue(), sb);
        if (it.hasNext()) {
          sb.append(", ");
        }
      }
      sb.append('}');
    } else if (v instanceof List<?>) {
      sb.append('[');
      Iterator<?> it = ((List<?>) v).iterator();
      while (it.hasNext()) {
        inspect(it.next(), sb);
        if (it.hasNext()) {
          sb.append(", ");
        }
      }
      sb.append(']');
    } else {
      string(String.valueOf(v), sb);
    }
  }

  /** Ruby String#inspect. 비ASCII(한글 등)는 그대로 둔다(UTF-8 문자열 기준). */
  private static void string(String s, StringBuilder sb) {
    sb.append('"');
    for (int i = 0; i < s.length(); i++) {
      char c = s.charAt(i);
      switch (c) {
        case '"': sb.append("\\\""); break;
        case '\\': sb.append("\\\\"); break;
        case '\n': sb.append("\\n"); break;
        case '\t': sb.append("\\t"); break;
        case '\r': sb.append("\\r"); break;
        case '\f': sb.append("\\f"); break;
        case 0x0B: sb.append("\\v"); break;
        case 0x08: sb.append("\\b"); break;
        case 0x07: sb.append("\\a"); break;
        case 0x1B: sb.append("\\e"); break;
        case '#':
          // Ruby 는 보간으로 읽힐 수 있는 #{ #$ #@ 앞의 # 을 이스케이프한다.
          char next = i + 1 < s.length() ? s.charAt(i + 1) : 0;
          sb.append(next == '{' || next == '$' || next == '@' ? "\\#" : "#");
          break;
        default:
          if (c < 0x20 || c == 0x7F) {
            sb.append(String.format("\\u%04X", (int) c));
          } else {
            sb.append(c);
          }
      }
    }
    sb.append('"');
  }

  /** Ruby Float#to_s: 1.0, 1.5, 1.0e+16, 1.0e-05. 1e-4 <= |x| < 1e16 구간은 고정소수점. */
  static String rubyFloat(double d) {
    if (Double.isNaN(d)) {
      return "NaN";
    }
    if (Double.isInfinite(d)) {
      return d > 0 ? "Infinity" : "-Infinity";
    }
    if (d == 0) {
      return (1 / d < 0) ? "-0.0" : "0.0";
    }
    BigDecimal bd = new BigDecimal(Double.toString(d)).stripTrailingZeros();
    double abs = Math.abs(d);
    if (abs >= 1e-4 && abs < 1e16) {
      String plain = bd.toPlainString();
      return plain.contains(".") ? plain : plain + ".0";
    }
    // 지수 표기: 가수는 소수점 포함, 지수는 부호와 최소 두 자리.
    String digits = bd.unscaledValue().abs().toString();
    int exp = digits.length() - 1 - bd.scale();
    String mantissa = digits.length() == 1 ? digits + ".0" : digits.charAt(0) + "." + digits.substring(1);
    return (d < 0 ? "-" : "") + mantissa + "e" + (exp < 0 ? "-" : "+") + String.format("%02d", Math.abs(exp));
  }
}
