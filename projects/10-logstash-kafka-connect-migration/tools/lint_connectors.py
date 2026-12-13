#!/usr/bin/env python3
"""커넥터 설정 정적 검사. 클러스터가 필요 없다.

stdin 으로 `yq -o=json '.connectors' <values>` 결과를 받는다.
검사 항목의 근거는 NAMING.md (네이밍 규칙), SINKS.md §4 의 `partition.blocks` 절.

검사는 두 층이다.
  - 커넥터 하나씩: 이름, DLQ, 스칼라 값, partition.blocks 형식      → lint()
  - 커넥터 사이:   같은 출력 대상에 쓰는 커넥터들의 partition.blocks → lint_cross()
"""
import json
import re
import sys

# NAMING.md 예외 ① — 토픽 이름이 정보를 거의 담지 않고 바꾸기 어려운 경우의 치환명.
# 새 항목은 NAMING.md 를 갱신하면서만 추가한다.
SUBST = {"service-a": "service-a_prd_applog"}

# <topic>-<도착지>[-n|-test]   도착지 = es|gcs|bq
#   -n 은 예외 ②(ES 다중 인덱스), -test 는 예외 ④(운영으로 옮기지 않는 시험 커넥터)
#   <topic> 자리는 Kafka 토픽 문자셋 그대로다 — 토픽에서 온 `-`·`.` 도 받는다(gateway-command-log-es).
#   첫 글자만 영숫자·`_` 로 제한한다. `.` 으로 시작하면 register Job 의 `/connectors/*.json` 글롭이
#   그 파일을 건너뛰고(숨김 파일), Kafka 는 `.`·`..` 토픽을 받지 않는다.
#   도착지는 맨 뒤 `-<es|gcs|bq>[-n|-test]` 로만 정해지므로 토픽에 `-` 가 있어도 나누는 방법은 하나다.
#   <topic> 이 실제 토픽인지는 정규식이 아니라 lint() 의 접두 검사(topics·SUBST 대조)가 지킨다.
#   단 접두 검사는 `topics` 가 비어 있지 않은 문자열일 때만 돈다 — `topics` 가 없거나 비었거나
#   `topics.regex` 를 쓰면 건너뛰므로, 그때는 형식만 맞으면 이름이 토픽과 달라도 통과한다.
NAME = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9._-]*)-(es|gcs|bq)(-\d+|-test)?$")
TOPIC_CHARS = re.compile(r"^[A-Za-z0-9._-]{1,249}$")

# ── partition.blocks (DateShardedTopic) ──────────────────────────────────────
# 기본값은 smt/date-sharded-topic DateShardedTopic.java 의 CONFIG_DEF 와 같아야 한다.
DST_TYPE = "com.example.kafka.connect.smt.DateShardedTopic"
DST_DEFAULTS = {"table.prefix": "", "separator": "_", "date.format": "yyyyMMdd"}
DEFAULT_BLOCK_SIZE = 1000
# Kafka 기본 라우터. 출력 토픽 이름(= index·테이블 이름)을 바꾸므로 따라가며 계산한다.
TS_ROUTER = "org.apache.kafka.connect.transforms.TimestampRouter"
RE_ROUTER = "org.apache.kafka.connect.transforms.RegexRouter"


def split_list(s):
    return [t.strip() for t in s.split(",") if t.strip()] if isinstance(s, str) else []


def parse_blocks(raw):
    """`a:0,b:1` → ({a: 0, b: 1}, 오류 목록). DateShardedTopic.parseBlocks 와 같은 규칙."""
    out, errs = {}, []
    for it in split_list(raw):
        topic, sep, num = it.rpartition(":")
        topic, num = topic.strip(), num.strip()
        if not sep or not topic or not num:
            errs.append(f"'토픽:정수' 형식이 아니다: '{it}'")
            continue
        try:
            n = int(num)
        except ValueError:
            errs.append(f"블록 번호가 정수가 아니다: '{it}'")
            continue
        if n < 0:
            errs.append(f"블록 번호는 0 이상이어야 한다: '{it}'")
        elif topic in out:
            errs.append(f"토픽이 중복 선언됐다: '{topic}'")
        else:
            out[topic] = n
    if len(set(out.values())) != len(out):
        errs.append("서로 다른 토픽이 같은 블록 번호를 쓴다")
    return out, errs


def transforms(cfg):
    """[(별칭, type, {하위키: 값})] — 별칭 이름이 아니라 type 으로 판별하기 위해."""
    out = []
    for alias in split_list(cfg.get("transforms")):
        pfx = f"transforms.{alias}."
        sub = {k[len(pfx):]: v for k, v in cfg.items() if k.startswith(pfx)}
        out.append((alias, str(sub.get("type", "")).strip(), sub))
    return out


def dst_of(cfg):
    """커넥터의 DateShardedTopic 설정 (없으면 None). 여러 개면 마지막 것."""
    found = None
    for alias, typ, sub in transforms(cfg):
        if typ == DST_TYPE:
            found = (alias, sub)
    return found


def block_size(sub):
    raw = sub.get("partition.block.size")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_BLOCK_SIZE, None
    try:
        n = int(str(raw).strip())
    except ValueError:
        return None, f"partition.block.size '{raw}' 가 정수가 아니다"
    return (n, None) if n >= 1 else (None, f"partition.block.size '{raw}' 는 1 이상이어야 한다")


def output_name(topic, cfg):
    """토픽 하나가 이 커넥터를 거쳐 쓰이는 출력 이름(index·테이블)을 템플릿으로 계산한다.

    날짜 부분은 `{yyyyMMdd}` 처럼 형식 그대로 남긴다 — 날짜가 같은 날 같은 이름이면 충돌이다.
    반환: (이름 템플릿 | None(판정 불가), 판정 불가 사유)
    """
    name = topic
    for alias, typ, sub in transforms(cfg):
        if typ == DST_TYPE:
            o = {k: sub.get(k, d) for k, d in DST_DEFAULTS.items()}
            pfx = str(o["table.prefix"]).strip() or name
            name = f"{pfx}{o['separator']}{{{o['date.format']}}}"
        elif typ == TS_ROUTER:
            fmt = sub.get("topic.format", "${topic}-${timestamp}")
            ts = sub.get("timestamp.format", "yyyyMMdd")
            name = fmt.replace("${topic}", name).replace("${timestamp}", f"{{{ts}}}")
        elif typ == RE_ROUTER:
            rx, rep = sub.get("regex"), sub.get("replacement")
            if not isinstance(rx, str) or not isinstance(rep, str):
                return None, f"transforms.{alias}(RegexRouter) 의 regex/replacement 가 없다"
            try:
                m = re.fullmatch(rx, name)  # RegexRouter 는 matcher.matches() — 전체 일치
            except re.error as e:
                return None, f"transforms.{alias}(RegexRouter) regex 를 해석하지 못했다: {e}"
            if m:
                name = m.expand(re.sub(r"\$(\d+)", r"\\g<\1>", rep))
    return name, None


def sink_target(cfg):
    """싱크 종류와, 문자열로 정확히 비교할 수 있는 목적지.

    ES 는 connection.url 을 넣지 않는다 — 같은 클러스터도 노드(ingest/coordination, -03/-05)마다
    URL 이 달라 문자열 비교로는 같은 클러스터인지 알 수 없다. 넣으면 같은 index 를 다른 노드
    URL 로 쓰는 두 커넥터를 '다른 대상'으로 보아 충돌을 놓친다(조용한 덮어쓰기).
    빼서 생기는 오탐(다른 클러스터의 같은 index 이름)은 blocks 를 맞추면 풀리고 무해하다.
    BQ project/dataset, GCS bucket 은 별칭이 없는 식별자라 넣는다.
    """
    cls = str(cfg.get("connector.class", ""))
    low = cls.lower()
    if "opensearch" in low or "elasticsearch" in low:
        return ("es",)
    if "bigquery" in low:
        return ("bq", str(cfg.get("project", "")), str(cfg.get("defaultDataset", "")))
    if "gcs" in low:
        return ("gcs", str(cfg.get("gcs.bucket.name", "")))
    return (cls,)


def lint(name, cfg):
    errs = []
    m = NAME.match(name)
    if not m:
        errs.append("이름 형식 위반 — <topic>-<es|gcs|bq>[-n|-test] 이어야 한다 (<topic> 은 [A-Za-z0-9._-], 첫 글자는 영숫자·`_`)")
    if "-" not in name and "_" in name:
        errs.append("구분자로 `_` 를 썼다 — `-` 를 쓴다 (DLQ 토픽 충돌 문자)")

    topics = cfg.get("topics")
    if m and isinstance(topics, str) and topics.strip():
        # 다중 토픽(`a,b`)도 검사한다. 예전에는 쉼표가 있으면 통째로 건너뛰어서
        # 이름과 무관한 토픽을 얼마든지 붙일 수 있었다.
        # 한 커넥터가 여러 토픽을 읽는 것 자체는 허용한다(EKS 전환기처럼 같은 스트림이
        # 두 이름으로 존재하는 경우). 다만 **이름 접두는 그중 하나와 일치**해야 한다.
        tl = [t.strip() for t in topics.split(",") if t.strip()]
        want = set(tl) | {SUBST[t] for t in tl if t in SUBST}
        if m.group(1) not in want:
            exp = "' / '".join(sorted({SUBST.get(t, t) for t in tl}))
            errs.append(f"이름 접두 '{m.group(1)}' 가 topics '{topics}' 와 다르다 (기대: '{exp}')")

    dlq = cfg.get("errors.deadletterqueue.topic.name")
    if dlq is not None and dlq != f"dlq-{name}":
        errs.append(f"DLQ '{dlq}' != 'dlq-{name}'")
    if not TOPIC_CHARS.match(f"dlq-{name}"):
        errs.append("dlq-<이름> 이 토픽 문자셋 [A-Za-z0-9._-] 또는 249자를 위반한다")

    if not cfg.get("connector.class"):
        errs.append("connector.class 가 없다")

    for k, v in cfg.items():
        if isinstance(v, (dict, list)):
            errs.append(f"{k}: 값이 스칼라가 아니다 ({type(v).__name__}) — Connect 가 HTTP 500 을 낸다")

    # partition.blocks 형식. SMT 도 configure() 에서 막지만 그건 태스크가 뜰 때(배포 후)다 —
    # config/validate 는 SMT 의 configure() 를 부르지 않으므로 머지 전에 여기서 본다.
    d = dst_of(cfg)
    if d:
        alias, sub = d
        _, berrs = parse_blocks(sub.get("partition.blocks"))
        errs += [f"transforms.{alias}.partition.blocks: {e}" for e in berrs]
        _, serr = block_size(sub)
        if serr:
            errs.append(f"transforms.{alias}.{serr}")
    return errs


def lint_cross(conns):
    """같은 출력 대상에 쓰는 커넥터들 사이의 partition.blocks 정합.

    출력 대상 = (싱크 종류, 정확히 비교 가능한 목적지, 출력 이름 템플릿).
    대상 하나에 서로 다른 토픽이 둘 이상 들어오면 문서 ID·insertId(<이름>+<partition>+<offset>)
    가 겹칠 수 있으므로, 그 대상에 쓰는 모든 커넥터가
      ① DateShardedTopic partition.blocks 를 갖고
      ② 같은 매핑(순서 무관)과 같은 partition.block.size 를 쓰고
      ③ 대상에 들어오는 모든 토픽을 blocks 에 선언해야 한다.
    토픽이 하나뿐인 대상은 검사하지 않는다(blocks 가 있어도 무해).

    반환: ({커넥터: [오류]}, [판정 불가 경고 문자열])
    """
    groups = {}  # 대상 → {커넥터: set(토픽)}
    warns = []
    for name, cfg in sorted(conns.items()):
        if not isinstance(cfg, dict):
            continue
        tl = split_list(cfg.get("topics"))
        if not tl:
            if cfg.get("topics.regex"):
                warns.append(f"{name}: topics.regex 라 읽는 토픽을 알 수 없다 — blocks 정합을 검사하지 못했다")
            continue
        tgt = sink_target(cfg)
        for t in tl:
            out, why = output_name(t, cfg)
            if out is None:
                warns.append(f"{name}: 출력 이름을 계산하지 못했다 — {why}")
                continue
            groups.setdefault(tgt + (out,), {}).setdefault(name, set()).add(t)

    errs = {}
    for key, members in sorted(groups.items()):
        topics = set().union(*members.values())
        if len(topics) < 2:
            continue
        where = f"{key[0]}:{key[-1]}" + (f" ({'/'.join(key[1:-1])})" if len(key) > 2 else "")
        who = ", ".join(sorted(members))
        head = f"출력 대상 {where} 에 토픽 {len(topics)}개({', '.join(sorted(topics))})가 합쳐진다 [{who}]"
        reasons = []

        blocks = {}  # 커넥터 → (매핑, block.size, 원문)
        for n in sorted(members):
            d = dst_of(conns[n])
            raw = d[1].get("partition.blocks") if d else None
            if not d or not split_list(raw):
                why = "DateShardedTopic 이 없다" if not d else f"transforms.{d[0]}.partition.blocks 가 없다"
                reasons.append(f"{n}: {why} — 다른 토픽과 문서 ID·insertId 가 겹친다")
                continue
            mp, _ = parse_blocks(raw)
            bs, _ = block_size(d[1])
            blocks[n] = (mp, bs, raw)

        if len({tuple(sorted(v[0].items())) for v in blocks.values()}) > 1:
            reasons.append("partition.blocks 가 커넥터마다 다르다: "
                           + " / ".join(f"{n}='{v[2]}'" for n, v in blocks.items()))
        if len({v[1] for v in blocks.values()}) > 1:
            reasons.append("partition.block.size 가 커넥터마다 다르다(생략 = 1000): "
                           + " / ".join(f"{n}={v[1]}" for n, v in blocks.items()))
        for n, (mp, _, _) in blocks.items():
            miss = sorted(topics - set(mp))
            if miss:
                reasons.append(f"{n}: partition.blocks 에 합쳐지는 토픽 {', '.join(miss)} 이 없다")

        if reasons:
            for n in members:
                errs.setdefault(n, []).append(head)
                errs[n] += [f"  · {r}" for r in reasons]
    return errs, warns


def main():
    try:
        conns = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        print(f"  FAIL  values 파싱 실패: {e}", file=sys.stderr)
        return 2
    if not isinstance(conns, dict) or not conns:
        print("  FAIL  connectors 가 비었거나 map 이 아니다", file=sys.stderr)
        return 2

    cross, warns = lint_cross(conns)
    bad = 0
    for name, cfg in sorted(conns.items()):
        if not isinstance(cfg, dict):
            print(f"  FAIL  {name}\n         - 설정이 map 이 아니다 ({type(cfg).__name__})")
            bad += 1
            continue
        errs = lint(name, cfg) + cross.get(name, [])
        print(("  OK    " if not errs else "  FAIL  ") + name)
        for e in errs:
            print(f"         - {e}")
        bad += bool(errs)
    for w in warns:
        print(f"  WARN  {w}")
    print(f"\n  정적 검사: {len(conns) - bad}/{len(conns)} 통과")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
