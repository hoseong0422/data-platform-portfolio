#!/usr/bin/env python3
"""DLQ 레코드를 읽어 매핑 충돌 판단 정보(원래 좌표, 사유, 충돌 필드의 값 타입·가린 값)를 뽑는다. 값 원문은 찍지 않는다.

입력은 그룹 없는 kafka-console-consumer 출력이다(DLQ.md §2-2 의 명령). 레코드마다 한 줄:
  CreateTime:<ms>|K|Offset:<n>|K|<헤더들 '|#|' 구분>|K|<key>|K|<value>
필요한 속성: print.timestamp, print.offset, print.headers, print.key, key.separator='|K|', headers.separator='|#|'.

  python3 -I dlq_inspect.py <raw>                 레코드마다 JSON 한 줄
  python3 -I dlq_inspect.py <raw> --summary       사유(필드·타입)별 건수, 원본 시각 범위, DLQ 오프셋 범위, 원본 좌표 중복
  python3 -I dlq_inspect.py <raw> --field a.b.c   충돌 필드 대신 이 경로의 값 모양을 본다

값 가림: 한글→가, 영문 대문자→A, 소문자→a, 숫자→9, 그 밖은 그대로, 32자에서 자른다. 사유 문구의 "Preview of field's value" 도 가린다.
헤더가 여러 벌(재처리 커넥터에서 다시 거부된 레코드)이면 첫 벌(처음 토픽 좌표)을 쓴다 — DlqReplay SMT 와 같은 기준이다.
"""
import collections
import datetime
import json
import re
import sys

REASON = re.compile(r'Action id: (\S+), Error message: .*?\[type=([a-z_]+), reason=(.*?)\]\](?:;|\s*$)', re.S)
FIELD = re.compile(r'failed to parse field \[([^\]]+)\]|object mapping for \[([^\]]+)\]|mapper \[([^\]]+)\]')
PREVIEW = re.compile(r"Preview of field's value: '.*?'", re.S)


def mask(v):
    if isinstance(v, bool) or v is None:
        return repr(v)
    if isinstance(v, (int, float)):
        return re.sub(r'\d', '9', str(v)) + f' ({type(v).__name__})'
    if isinstance(v, str):
        sh = re.sub(r'[가-힣]', '가', v)
        sh = re.sub(r'[a-z]', 'a', re.sub(r'[A-Z]', 'A', re.sub(r'\d', '9', sh)))
        return f'"{sh[:32]}{"…" if len(sh) > 32 else ""}" (str, len {len(v)})'
    if isinstance(v, dict):
        return '{' + ', '.join(f'{k}: {type(x).__name__}' for k, x in list(v.items())[:8]) + '}'
    if isinstance(v, list):
        return '[' + ', '.join(mask(x) for x in v[:10]) + (f', … 총 {len(v)}' if len(v) > 10 else '') + ']'
    return type(v).__name__


def get(d, path):
    """점 경로. 중간에 배열이 있으면 원소마다 따라간다(ES 가 객체 배열을 펼쳐 매핑하는 것과 같다). 없으면 None."""
    cur = [d]
    for p in path.split('.'):
        cur = [x[p] for c in cur for x in (c if isinstance(c, list) else [c]) if isinstance(x, dict) and p in x]
    if not cur:
        return None
    return cur[0] if len(cur) == 1 else cur


def parse(raw):
    for chunk in re.split(r'(?m)^(?=CreateTime:)', raw):
        if not chunk.strip():
            continue
        parts = chunk.rstrip('\n').split('|K|')
        if len(parts) < 5:
            continue
        headers = {}
        for h in parts[2].split('|#|'):
            k, _, v = h.partition(':')
            headers.setdefault(k, []).append(v)
        yield dict(ts=int(parts[0].split(':', 1)[1]), dlq_offset=int(parts[1].split(':', 1)[1]),
                   headers=headers, value='|K|'.join(parts[4:]))


def inspect(r, field=None):
    h = r['headers']

    def first(k):
        return h.get('__connect.errors.' + k, ['-'])[0]

    msg = first('exception.message')
    m = REASON.search(msg)
    reason = PREVIEW.sub("Preview of field's value: '<가림>'", m.group(3) if m else msg[:300])
    fld = field
    if fld is None:
        fm = FIELD.search(reason)
        fld = next((g for g in fm.groups() if g), None) if fm else None
    try:
        val = json.loads(r['value'])
    except ValueError:
        val = None
    if val is None or fld is None:
        shown = '<값 파싱 불가>' if val is None else '<필드 모름>'
    else:
        v = get(val, fld)
        shown = '<없음>' if v is None else mask(v)
    return dict(
        dlq_offset=r['dlq_offset'], create_time_ms=r['ts'],
        topic=first('topic'), partition=first('partition'), offset=first('offset'),
        connector=first('connector.name'), stage=first('stage'),
        action_id=m.group(1) if m else None, type=m.group(2) if m else None,
        reason=reason[:300], field=fld, value_masked=shown,
        header_sets=len(h.get('__connect.errors.topic', [])))


def utc(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ')


def summarize(rows):
    """사유별 요약을 dict 목록으로 돌려준다(--summary 가 한 줄씩 찍는 것과 같다). dlq_replay.py 도 쓴다."""
    out = []
    groups = collections.defaultdict(list)
    for x in rows:
        key = re.sub(r" in document with id '[^']*'\.?", '', x['reason'] or '')
        key = re.sub(r"Preview of field's value: '<가림>'", '', key).strip()
        groups[(x['connector'], x['stage'], x['type'], key[:200])].append(x)
    for (conn, stage, typ, key), xs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        coords = collections.Counter((x['topic'], x['partition'], x['offset']) for x in xs)
        shapes = collections.Counter(x['value_masked'] for x in xs)
        idx = collections.Counter((x['action_id'] or '').split('+')[0] for x in xs)
        out.append(dict(
            connector=conn, stage=stage, type=typ, reason=key, field=xs[0]['field'],
            records=len(xs), unique_originals=len(coords), max_copies=max(coords.values()),
            record_time=[utc(min(x['create_time_ms'] for x in xs)), utc(max(x['create_time_ms'] for x in xs))],
            dlq_offset=[min(x['dlq_offset'] for x in xs), max(x['dlq_offset'] for x in xs)],
            example_offset='+'.join(map(str, next(iter(coords)))),
            indices=dict(idx.most_common(5)), value_shapes=dict(shapes.most_common(3))))
    return out


def summary(rows):
    for s in summarize(rows):
        print(json.dumps(s, ensure_ascii=False))


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    field = argv[argv.index('--field') + 1] if '--field' in argv else None
    with open(argv[1], encoding='utf-8') as f:
        rows = [inspect(r, field) for r in parse(f.read())]
    if '--summary' in argv:
        summary(rows)
    else:
        for x in rows:
            print(json.dumps(x, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
