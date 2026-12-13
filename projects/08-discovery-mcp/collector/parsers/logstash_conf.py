"""Logstash 파이프라인 설정(.conf) 파서.

공식 문법(treetop)을 그대로 옮기지 않고 리니지에 필요한 만큼만 해석한다:
  section(input/filter/output) → plugin(name { key => value }) 목록 + 그 plugin 을 감싼 조건식.
값은 문자열 / bareword / 숫자 / 배열 / 해시를 지원한다. 조건식은 평가하지 않고 원문 문자열로만 남긴다
(어느 출력이 어느 토픽에서 오는지 정확히 가르는 데 쓰기엔 조건식이 자유도가 높다 — 파이프라인 안의
모든 input 을 모든 output 에 잇는 것이 기본이고, 조건식은 진단·후속 정교화용).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

SECTIONS = ("input", "filter", "output")


@dataclass
class Plugin:
    section: str
    name: str
    settings: dict[str, Any]
    conditions: list[str] = field(default_factory=list)


class ParseError(ValueError):
    pass


# ── 토크나이저 ────────────────────────────────────────────────────────────
_TOKEN_RE = re.compile(r"""
    (?P<ws>\s+)
  | (?P<comment>\#[^\n]*)
  | (?P<dq>"(?:[^"\\]|\\.)*")
  | (?P<sq>'(?:[^'\\]|\\.)*')
  | (?P<arrow>=>)
  | (?P<op>==|!=|<=|>=|=~|!~|<|>)
  | (?P<sym>[{}\[\],()])
  | (?P<word>[^\s{}\[\],()"'\#=<>!~]+)
  | (?P<other>.)
""", re.X | re.S)


def _tokenize(text: str) -> list[tuple[str, str]]:
    toks: list[tuple[str, str]] = []
    pos = 0
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:  # pragma: no cover — 'other' 가 모든 문자를 받는다
            raise ParseError(f"tokenize failed at {pos}")
        kind = m.lastgroup
        val = m.group(kind)
        pos = m.end()
        if kind in ("ws", "comment"):
            continue
        # 정규식 리터럴: `=~ /.../` 의 / 는 word 로 잘게 잘리므로 다시 붙인다
        if kind == "word" and val.startswith("/") and toks and toks[-1][1] in ("=~", "!~"):
            end = pos - len(val) + 1
            while end < len(text):
                if text[end] == "\\":
                    end += 2
                    continue
                if text[end] == "/":
                    break
                end += 1
            val = text[pos - len(val):end + 1]
            pos = end + 1
            kind = "regex"
        if kind in ("dq", "sq"):
            toks.append(("str", _unquote(val)))
        else:
            toks.append((kind if kind != "other" else "word", val))
    return toks


def _unquote(s: str) -> str:
    body = s[1:-1]
    return re.sub(r"\\(.)", lambda m: m.group(1) if m.group(1) in "\"'\\" else "\\" + m.group(1), body)


# ── 파서 ─────────────────────────────────────────────────────────────────
class _Parser:
    def __init__(self, toks: list[tuple[str, str]]):
        self.t = toks
        self.i = 0

    def peek(self, k: int = 0) -> tuple[str, str] | None:
        j = self.i + k
        return self.t[j] if j < len(self.t) else None

    def next(self) -> tuple[str, str]:
        tok = self.peek()
        if tok is None:
            raise ParseError("unexpected end of config")
        self.i += 1
        return tok

    def expect(self, val: str) -> None:
        tok = self.next()
        if tok[1] != val:
            raise ParseError(f"expected {val!r}, got {tok[1]!r} at token {self.i}")

    def parse(self) -> list[Plugin]:
        plugins: list[Plugin] = []
        while self.peek() is not None:
            kind, name = self.next()
            if name not in SECTIONS:
                raise ParseError(f"unknown top-level section {name!r}")
            self.expect("{")
            self._block(name, [], plugins)
        return plugins

    def _block(self, section: str, conds: list[str], out: list[Plugin]) -> None:
        """`{` 다음부터 짝이 맞는 `}` 까지: plugin 과 조건 분기."""
        while True:
            tok = self.peek()
            if tok is None:
                raise ParseError("unterminated block")
            if tok[1] == "}":
                self.i += 1
                return
            if tok[1] == "if":
                self._conditional(section, conds, out)
                continue
            _, name = self.next()
            self.expect("{")
            out.append(Plugin(section, name, self._settings(), list(conds)))

    def _conditional(self, section: str, conds: list[str], out: list[Plugin]) -> None:
        """if / else if / else 체인. 각 분기 plugin 에 '앞 분기들이 거짓' 조건까지 붙인다."""
        self.next()  # if
        expr = self._cond_expr()
        self.expect("{")
        self._block(section, conds + [expr], out)
        negated = [expr]
        while self.peek() and self.peek()[1] == "else":
            self.next()
            prior = f"not ({' or '.join(negated)})"
            if self.peek() and self.peek()[1] == "if":
                self.next()
                expr = self._cond_expr()
                self.expect("{")
                self._block(section, conds + [f"{prior} and {expr}"], out)
                negated.append(expr)
            else:
                self.expect("{")
                self._block(section, conds + [prior], out)
                break

    def _cond_expr(self) -> str:
        """조건식 원문 — 깊이 0 의 `{` 직전까지 (그 `{` 는 소비하지 않는다)."""
        parts: list[str] = []
        depth = 0
        while True:
            tok = self.peek()
            if tok is None:
                raise ParseError("unterminated condition")
            if tok[1] == "{" and depth == 0 and tok[0] == "sym":
                return " ".join(parts)
            if tok[0] == "sym" and tok[1] in "([":
                depth += 1
            elif tok[0] == "sym" and tok[1] in ")]":
                depth -= 1
            parts.append(f'"{tok[1]}"' if tok[0] == "str" else tok[1])
            self.i += 1

    def _settings(self) -> dict[str, Any]:
        settings: dict[str, Any] = {}
        while True:
            tok = self.next()
            if tok[1] == "}":
                return settings
            key = tok[1]
            self.expect("=>")
            val = self._value()
            # 같은 키가 반복되면(예: add_field 여러 번) 리스트로 모은다
            if key in settings:
                prev = settings[key]
                settings[key] = (prev if isinstance(prev, list) else [prev]) + [val]
            else:
                settings[key] = val

    def _value(self) -> Any:
        kind, val = self.next()
        if val == "[" and kind == "sym":
            items: list[Any] = []
            while True:
                if self.peek() and self.peek()[1] == "]":
                    self.next()
                    return items
                items.append(self._value())
                if self.peek() and self.peek()[1] == ",":
                    self.next()
        if val == "{" and kind == "sym":
            h: dict[str, Any] = {}
            while True:
                tok = self.next()
                if tok[1] == "}":
                    return h
                if tok[1] == ",":
                    continue
                self.expect("=>")
                h[tok[1]] = self._value()
        return val


def parse_conf(text: str) -> list[Plugin]:
    """conf 텍스트 → Plugin 목록. 문법 오류는 ParseError."""
    return _Parser(_tokenize(text)).parse()
