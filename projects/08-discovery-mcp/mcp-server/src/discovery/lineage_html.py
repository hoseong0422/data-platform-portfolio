"""인터랙티브 lineage 그래프용 HTML 빌더 (self-contained SVG, CDN 불필요).

Embed(html=...) 컴포넌트로 iframe srcdoc 임베드.

build_lineage_html:
  - 그래프 노드의 depth/side 로 좌→우 레이어드 배치를 서버에서 계산 (barycenter 정렬)
  - discovery-pipeline-review.html 의 카드형 노드 디자인 이식
    (좌측 accent 바 = 소스색, 짧은 asset_id + 소스 라벨 서브텍스트)
  - 엣지 색 = relation. 노드 hover/focus 시 연결 엣지·인접 노드만 강조(dim/hot)
  - Fit / +/- 줌 (스크롤 이동). 외부 스크립트 없음 → CDN 차단 리스크 없음.

build_diagnostic_html:
  - Embed iframe 자가진단용 (inline script / CDN 로드 가능 여부 등 단계별 확인).
    build_lineage_html(diagnostic=True) 로 호출.
"""
from __future__ import annotations

import html as _html
import json
from collections import defaultdict
from typing import Any


CYTOSCAPE_VERSION = "3.30.4"
DAGRE_VERSION = "0.8.5"
CYTOSCAPE_DAGRE_VERSION = "2.5.0"


def _short(asset_id: str) -> str:
    return asset_id.split(".", 1)[-1] if "." in asset_id else asset_id


# build_columns_table_html(standalone=True) 용 — 메인 템플릿의 #col-table 규칙과 동일.
_COL_TABLE_CSS = """
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, sans-serif; }
  #col-table { padding: 4px 2px; }
  #col-table details {
    margin-bottom: 16px; background: #fff; border: 1px solid #e2e8f0;
    border-radius: 8px; padding: 8px 14px;
  }
  #col-table summary { cursor: pointer; font-size: 14px; padding: 4px 0; }
  #col-table summary b { color: #1e40af; }
  #col-table table {
    width: 100%; border-collapse: collapse; margin-top: 8px;
    font-size: 12px; font-family: ui-monospace, monospace;
  }
  #col-table th, #col-table td {
    text-align: left; padding: 6px 10px; border-bottom: 1px solid #f1f5f9;
  }
  #col-table th { background: #f8fafc; font-weight: 600; color: #475569; }
  #col-table tr:hover td { background: #f8fafc; }
  #col-table details.fallback { border-color: #fcd34d; background: #fffbeb; }
  #col-table details.fallback summary b { color: #78350f; }
  #col-table .badge-fallback {
    display: inline-block; padding: 1px 6px; border-radius: 4px;
    background: #fde68a; color: #78350f; font-size: 11px; font-weight: 600;
  }
  #col-table td.muted { color: #94a3b8; font-style: italic; }
"""


def build_columns_table_html(graph: dict[str, Any], *, standalone: bool = False) -> str:
    """column lineage graph 의 pair (src→dst) 별 컬럼 매핑 표 HTML.

    fallback only pair (자산 단위 보강 — 컬럼 매핑 미추적) 는 source 자산의
    catalog_columns 컬럼 리스트만 보여준다.

    standalone=True 면 단독 Embed(iframe srcdoc) 용 full HTML 문서로 감싼다.
    엣지가 없으면 빈 문자열.
    """
    pair_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for e in graph["edges"]:
        pair_groups[(e["src"], e["dst"])].append(e)
    if not pair_groups:
        return ""
    source_columns_map: dict[str, list[str]] = graph.get("source_columns") or {}

    rows_html: list[str] = []
    for (src, dst), es in pair_groups.items():
        fallback_only = all(e.get("fallback") for e in es)
        if fallback_only:
            src_cols = source_columns_map.get(src) or []
            if src_cols:
                tbody = "".join(
                    f"<tr><td>{_html.escape(c)}</td><td class='muted'>?</td></tr>"
                    for c in src_cols
                )
            else:
                tbody = (
                    "<tr><td colspan='2' class='muted'>"
                    "catalog_columns 에 컬럼 정보 없음 (그룹 자산 또는 미수집 자산)"
                    "</td></tr>"
                )
            count_label = (
                f"source 컬럼 {len(src_cols)}"
                if src_cols else "컬럼 정보 없음"
            )
            rows_html.append(
                f"<details open class='fallback'>"
                f"<summary><b>{_html.escape(_short(src))}</b> → "
                f"<b>{_html.escape(_short(dst))}</b> · "
                f"<span class='badge-fallback'>매핑 미추적</span> · "
                f"{count_label}</summary>"
                f"<table><thead><tr>"
                f"<th>Source Column</th><th>Target Column</th>"
                f"</tr></thead><tbody>{tbody}</tbody></table></details>"
            )
            continue

        tracked = [e for e in es if not e.get("fallback")]
        es_sorted = sorted(
            tracked,
            key=lambda e: (
                (e.get("dst_column") or "").lower(),
                (e.get("src_column") or "").lower(),
            ),
        )
        tbody = "".join(
            f"<tr><td>{_html.escape(e.get('src_column') or '-')}</td>"
            f"<td>{_html.escape(e.get('dst_column') or '-')}</td></tr>"
            for e in es_sorted
        )
        rows_html.append(
            f"<details open>"
            f"<summary><b>{_html.escape(_short(src))}</b> → "
            f"<b>{_html.escape(_short(dst))}</b> · {len(es_sorted)} columns</summary>"
            f"<table><thead><tr>"
            f"<th>Source Column</th><th>Target Column</th>"
            f"</tr></thead><tbody>{tbody}</tbody></table></details>"
        )
    inner = '<div id="col-table">' + "\n".join(rows_html) + "</div>"
    if not standalone:
        return inner
    return (
        "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
        f"<style>{_COL_TABLE_CSS}</style></head><body>{inner}</body></html>"
    )


def build_diagnostic_html() -> str:
    """진단용 HTML — Embed iframe 에서 어디까지 동작하는지 단계별 자가진단.

    화면에 다음을 순차 표시:
      [1] HTML/CSS 렌더 OK (이게 안 보이면 srcdoc 자체가 안 들어감)
      [2] inline script 동작 OK
      [3] window/document API 접근 OK
      [4] CDN script (cytoscape) 로드 OK 또는 FAILED
      [5] sandbox 정보 (origin, parent 접근 여부)
      [6] globalThis.mcp.ui 존재 여부 (MCP Apps host 채널)
    """
    return """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<style>
  body { font-family: ui-monospace, monospace; font-size: 13px; padding: 16px; background: #f8fafc; }
  h1 { font-size: 16px; margin: 0 0 12px 0; color: #1e293b; }
  .row { padding: 6px 10px; margin: 4px 0; border-radius: 4px; background: #fff; border: 1px solid #e2e8f0; }
  .ok { color: #166534; background: #f0fdf4; border-color: #86efac; }
  .fail { color: #991b1b; background: #fef2f2; border-color: #fca5a5; }
  .info { color: #1e40af; background: #eff6ff; border-color: #93c5fd; }
  .label { display: inline-block; width: 28px; font-weight: 700; }
  pre { white-space: pre-wrap; word-break: break-all; margin: 4px 0; font-size: 11px; color: #475569; }
</style>
</head>
<body>
<h1>Embed iframe 자가진단</h1>
<div id="r1" class="row ok"><span class="label">[1]</span> HTML/CSS 렌더 OK (이 줄이 보이면 srcdoc 은 들어옴)</div>
<div id="r2" class="row fail"><span class="label">[2]</span> inline script 안 돌고 있음</div>
<div id="r3" class="row fail"><span class="label">[3]</span> window/document API 미확인</div>
<div id="r4" class="row info"><span class="label">[4]</span> CDN script 로드 시도 중...</div>
<div id="r5" class="row info"><span class="label">[5]</span> sandbox 정보 수집 중...</div>
<div id="r6" class="row info"><span class="label">[6]</span> globalThis.mcp.ui 채널 미확인</div>
<script>
try {
  document.getElementById('r2').className = 'row ok';
  document.getElementById('r2').innerHTML = '<span class="label">[2]</span> inline script 동작 OK';

  document.getElementById('r3').className = 'row ok';
  document.getElementById('r3').innerHTML = '<span class="label">[3]</span> window/document API 접근 OK · UA: '
    + navigator.userAgent.slice(0, 80);

  // [5] sandbox / origin
  const sandboxInfo = [
    'origin=' + (location.origin || '(null/srcdoc)'),
    'href=' + location.href.slice(0, 60),
    'parent=' + (window.parent === window ? 'self (top)' : 'has parent'),
  ];
  try { sandboxInfo.push('parent.location=' + window.parent.location.origin); }
  catch(e) { sandboxInfo.push('parent blocked: ' + e.name); }
  const r5 = document.getElementById('r5');
  r5.className = 'row info';
  r5.innerHTML = '<span class="label">[5]</span> sandbox 정보:<pre>' + sandboxInfo.join('\\n') + '</pre>';

  // [6] MCP Apps channel
  const r6 = document.getElementById('r6');
  if (typeof globalThis !== 'undefined' && globalThis.mcp && globalThis.mcp.ui) {
    r6.className = 'row ok';
    r6.innerHTML = '<span class="label">[6]</span> globalThis.mcp.ui 채널 존재함 · keys=' + Object.keys(globalThis.mcp.ui).join(',');
  } else {
    const has_mcp = typeof globalThis !== 'undefined' && typeof globalThis.mcp !== 'undefined';
    r6.className = 'row fail';
    r6.innerHTML = '<span class="label">[6]</span> globalThis.mcp.ui 없음 (mcp obj exists=' + has_mcp + ')';
  }

  // [4] CDN script load test
  const s = document.createElement('script');
  s.src = 'https://cdn.jsdelivr.net/npm/cytoscape@3.30.4/dist/cytoscape.min.js';
  s.onload = () => {
    const r4 = document.getElementById('r4');
    r4.className = 'row ok';
    r4.innerHTML = '<span class="label">[4]</span> cytoscape CDN 로드 OK · cytoscape='
      + (typeof cytoscape) + ' v' + (cytoscape && cytoscape.version);
  };
  s.onerror = (e) => {
    const r4 = document.getElementById('r4');
    r4.className = 'row fail';
    r4.innerHTML = '<span class="label">[4]</span> cytoscape CDN 로드 FAILED (CSP/sandbox 차단 가능)';
  };
  document.head.appendChild(s);
} catch (e) {
  document.body.innerHTML += '<div class="row fail">EXCEPTION: ' + e.name + ' ' + e.message + '</div>';
}
</script>
</body>
</html>
"""


# ──────────────────────────────────────────────────────────────────────────────
# 리포트 스타일 self-contained SVG lineage (CDN 불필요)
#
# discovery-pipeline-review.html 의 카드형 노드 + dim/hot hover 디자인을 이식.
# cytoscape/dagre CDN 의존을 제거하고, 그래프 노드가 이미 갖고 있는 depth/side 로
# 좌→우 레이어드 배치를 서버에서 계산해 인라인 SVG 로 렌더한다.
#   - col = root 0, upstream(side=up) 왼쪽(-depth), downstream(side=down) 오른쪽(+depth)
#   - 노드 색/서브텍스트 = asset_id 접두사로 소스 판별 (추가 BQ 조회 없음)
#   - 엣지 = relation (색). hover 시 연결 엣지·인접 노드만 강조, 나머지는 흐리게.
# ──────────────────────────────────────────────────────────────────────────────

# 카드는 리포트 스타일로 절제: 흰 배경 + 중립 회색 테두리, 소스 색은 좌측 바에만.
# 소스별: (좌측 바 색, 라벨)
_FAMILY = {
    "bq":     ("#1F3A5F", "BigQuery"),
    "mysql":  ("#A9741F", "MySQL"),
    "looker": ("#2C6E63", "Looker"),
    "sq":     ("#6C4E97", "예약쿼리"),
    # 로그 파이프라인 (BQ 적재 이전 구간)
    "service": ("#5B6470", "서비스"),
    "container": ("#7D6B5D", "컨테이너"),
    "kafka":  ("#8C3B4A", "Kafka"),
    "gcs":    ("#4F6D8F", "GCS"),
    "es":     ("#5E7A3A", "ES"),
}
_CARD_FILL = "#FFFFFF"
_CARD_BORDER = "#DDE2DE"
_CARD_BORDER_ROOT = "#1F3A5F"   # root 만 살짝 강조 (여전히 흰 배경)
_INK = "#1B2430"                # 제목 — 소스와 무관하게 동일한 어두운 잉크
_SUB = "#556072"                # 서브텍스트
# relation별 엣지 기본색
_REL_COLOR = {
    "bq_query":        "#7E97B4",
    "embulk":          "#C6A25F",
    "scheduled_query": "#A394C4",
    "looker_query":    "#7FAEA5",
    "column":          "#E0A94A",
    "service_owns":    "#C8C2BB",
    "kafka_produce":   "#B4ADA6",
    "logstash":        "#C79A9F",
    "kafka_connect":   "#93AFC8",
    "log_load":        "#A3B58A",
}

# 로그 파이프라인 자산 접두사 → family
_LOG_PREFIX = {"service:": "service", "container:": "container", "kafka:": "kafka", "gcs:": "gcs", "es:": "es"}


def _family(asset_id: str) -> str:
    for p, fam in _LOG_PREFIX.items():
        if asset_id.startswith(p):
            return fam
    if asset_id.startswith("mysql:"):
        return "mysql"
    if asset_id.startswith("scheduled_query:"):
        return "sq"
    if asset_id.startswith("looker"):
        return "looker"
    return "bq"


def _truncate(s: str, n: int = 30) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


# ui-monospace 12px 의 실측 글리프 폭 = 7.23px (= 0.6025em). 문자수로 자르면 카드 폭과
# 어긋나므로(30자 = 217px > 카드 가용 195px 였다) em 비율로 픽셀 예산을 계산한다.
_MONO_EM = 0.6025


def _disp_w(s: str, font_px: float) -> float:
    """monospace 렌더 폭(px). CJK/전각은 2배 폭으로 계산한다."""
    units = sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)
    return units * font_px * _MONO_EM


def _fit_px(s: str, budget_px: float, font_px: float) -> str:
    """budget_px 안에 들어가도록 뒤를 잘라 '…' 를 붙인다."""
    if _disp_w(s, font_px) <= budget_px:
        return s
    ell = _disp_w("…", font_px)
    out: list[str] = []
    used = 0.0
    for ch in s:
        w = _disp_w(ch, font_px)
        if used + w + ell > budget_px:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def _parts(asset_id: str) -> tuple[str, str, str]:
    """asset_id → (project, dataset, table). 없는 자리는 빈 문자열.

    BQ `project.dataset.table`, `scheduled_query:project.dataset.table_*`,
    `mysql:db.table`(project 없음), `embulk:NAME`(단일 토큰) 을 모두 처리한다.
    로그 파이프라인 자산은 토픽·인덱스 이름에 `.` 이 들어갈 수 있어 첫 구분자에서만 자른다:
    `kafka:{cluster}.{topic}` → (cluster, topic), `gcs:{bucket}/{prefix}/` → (bucket, prefix),
    `es:{cluster}.{index}` → (cluster, index), `service:{name}` / `container:{name}` → ("", name).
    """
    fam = _family(asset_id)
    if fam in ("kafka", "es", "gcs", "service", "container"):
        body = asset_id.split(":", 1)[1]
        if fam in ("service", "container"):  # 3행 자산 유형이 이름을 대신한다 — namespace 행은 비운다
            return "", "", body
        sep = "/" if fam == "gcs" else "."
        head, _, tail = body.partition(sep)
        return "", head, tail.rstrip("/") or head
    body = asset_id
    for p in ("mysql:", "scheduled_query:", "embulk:", "looker:"):
        if asset_id.startswith(p):
            body = asset_id[len(p) :]
            break
    segs = body.split(".")
    if len(segs) >= 3:
        return segs[0], ".".join(segs[1:-1]), segs[-1]
    if len(segs) == 2:
        return "", segs[0], segs[1]
    return "", "", body


def _esc_attr(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _layout_lineage(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
) -> tuple[dict[str, int], dict[str, int]]:
    """side/depth → (col, row). row 는 barycenter 정렬로 엣지 교차를 완화한다."""
    col_of: dict[str, int] = {}
    for n in nodes:
        side = n.get("side", "root")
        d = int(n.get("depth", 0))
        col_of[n["id"]] = 0 if side == "root" else (-d if side == "up" else d)
    if col_of:
        mn = min(col_of.values())
        for k in list(col_of):
            col_of[k] -= mn

    cols: dict[int, list[str]] = defaultdict(list)
    for n in nodes:
        cols[col_of[n["id"]]].append(n["id"])
    order = {c: list(ids) for c, ids in cols.items()}

    adj: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        s, t = e["src"], e["dst"]
        adj[s].append(t)
        adj[t].append(s)

    colvals = sorted(cols)
    for _ in range(4):
        for c in colvals:
            pin = {cc: {nid: i for i, nid in enumerate(order[cc])} for cc in colvals}

            def bary(nid: str, _c: int = c, _pin=pin) -> float:
                ps = [
                    _pin[col_of[m]][m]
                    for m in adj[nid]
                    if col_of[m] in _pin and m in _pin[col_of[m]]
                ]
                return sum(ps) / len(ps) if ps else _pin[_c][nid]

            order[c].sort(key=bary)

    row_of: dict[str, int] = {}
    for c in colvals:
        for i, nid in enumerate(order[c]):
            row_of[nid] = i
    return col_of, row_of


def _svg_lineage(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    root_id: str,
    *,
    col_mode: bool,
) -> tuple[str, int, int]:
    # COL_W/ROW_H = 열/행 피치. 노드 크기(NW/NH) 대비 여백:
    #   가로 gap = COL_W - NW = 80, 세로 gap = ROW_H - NH = 30
    # 3행 카드(table / namespace / 유형) 기준. 세로 gap 을 44→30 으로 줄인 이유는
    # pages/lineage.py 의 Embed height 가 1400px 로 고정돼 있어서다 — gap 44 를 그대로
    # 두면 12행 그래프가 1424px 로 예산을 넘겨 iframe 안에서 잘린다.
    COL_W, ROW_H, NW, NH, PAD = 340, 100, 260, 70, 30
    # 카드 안쪽 텍스트 예산: 좌 15 / 우 12 패딩 제외
    TEXT_BUDGET = NW - 27
    col_of, row_of = _layout_lineage(nodes, edges)
    if not col_of:
        return '<svg id="lin" viewBox="0 0 10 10"></svg>', 10, 10
    maxcol = max(col_of.values())
    maxrow = max(row_of.values()) if row_of else 0
    W = PAD * 2 + maxcol * COL_W + NW
    H = PAD * 2 + maxrow * ROW_H + NH

    def nx(nid: str) -> float:
        return PAD + col_of[nid] * COL_W

    def ny(nid: str) -> float:
        return PAD + row_of[nid] * ROW_H

    out: list[str] = []
    out.append(
        '<svg id="lin" viewBox="0 0 %d %d" xmlns="http://www.w3.org/2000/svg" '
        'font-family="ui-sans-serif,system-ui,sans-serif" '
        'style="width:%dpx;height:%dpx">' % (W, H, W, H)
    )
    out.append("<defs>")
    for rel, col in _REL_COLOR.items():
        out.append(
            '<marker id="ar-%s" markerWidth="7" markerHeight="7" refX="6" refY="3.2" '
            'orient="auto" markerUnits="userSpaceOnUse">'
            '<path d="M0,0 L6.5,3.2 L0,6.4 Z" fill="%s"/></marker>' % (rel, col)
        )
    out.append("</defs>")

    # 엣지 (노드 뒤에 깔림)
    for e in edges:
        s, t = e["src"], e["dst"]
        if s not in col_of or t not in col_of:
            continue
        rel = e.get("relation", "bq_query")
        marker = rel if rel in _REL_COLOR else "bq_query"
        rc = _REL_COLOR.get(rel, "#C9CFD4")
        smid = ny(s) + NH / 2
        tmid = ny(t) + NH / 2
        if nx(t) >= nx(s):
            x1, y1, x2, y2 = nx(s) + NW, smid, nx(t), tmid
        else:
            x1, y1, x2, y2 = nx(s), smid, nx(t) + NW, tmid
        cxm = (x1 + x2) / 2
        dash = ' stroke-dasharray="5 4"' if e.get("fallback") else ""
        out.append(
            '<path class="wire" data-from="%s" data-to="%s" '
            'd="M%.0f,%.0f C%.0f,%.0f %.0f,%.0f %.0f,%.0f" fill="none" '
            'stroke="%s" stroke-width="1.5"%s marker-end="url(#ar-%s)"/>'
            % (
                _esc_attr(s), _esc_attr(t),
                x1, y1, cxm, y1, cxm, y2, x2, y2,
                rc, dash, marker,
            )
        )
        if col_mode and e.get("label"):
            out.append(
                '<text class="elabel" x="%.0f" y="%.0f" text-anchor="middle" '
                'font-size="10" fill="#5A6472">%s</text>'
                % (cxm, (y1 + y2) / 2 - 3, _html.escape(e["label"]))
            )

    # namespace 행: 그래프 안에 프로젝트가 2개 이상일 때만 project 를 노출한다.
    # 단일 프로젝트 그래프(현재 카탈로그 실데이터가 그렇다)에서 카드마다 project 를
    # 반복하면 1행의 절반을 상수가 차지한다. 반대로 다중 프로젝트면 카드에 project 가
    # 보이는 것 자체가 "cross-project hop" 신호가 된다.
    projects = {p for p in (_parts(n["id"])[0] for n in nodes if n["id"] in col_of) if p}
    show_project = len(projects) > 1

    # 노드 — 3행 카드: 1행 table(식별력 최상), 2행 namespace, 3행 자산 유형.
    for i, n in enumerate(nodes):
        nid = n["id"]
        if nid not in col_of:
            continue
        bar_color, famlabel = _FAMILY[_family(nid)]
        x, y = nx(nid), ny(nid)
        is_root = nid == root_id
        border = _CARD_BORDER_ROOT if is_root else _CARD_BORDER
        bw = 1.6 if is_root else 1.0
        proj, dset, tbl = _parts(nid)
        ns = ".".join([p for p in ((proj if show_project else ""), dset) if p])
        out.append(
            '<g class="node-g%s" data-id="%s" tabindex="0" role="button" '
            'aria-pressed="false" aria-label="%s">'
            % (" root" if is_root else "", _esc_attr(nid), _esc_attr(nid))
        )
        out.append("<title>%s</title>" % _html.escape(nid))
        out.append(
            '<rect class="ncard" x="%d" y="%d" width="%d" height="%d" rx="8" '
            'fill="%s" stroke="%s" stroke-width="%.1f"/>'
            % (x, y, NW, NH, _CARD_FILL, border, bw)
        )
        out.append(
            '<rect x="%d" y="%d" width="4" height="%d" rx="2" fill="%s"/>'
            % (x, y, NH, bar_color)
        )
        # 카드 밖으로 글자가 삐져나오지 않도록 clip (SVG text 는 기본적으로 clip 안 됨)
        out.append(
            '<clipPath id="cp%d"><rect x="%d" y="%d" width="%d" height="%d" rx="8"/>'
            "</clipPath>" % (i, x, y, NW, NH)
        )
        out.append('<g clip-path="url(#cp%d)">' % i)
        out.append(
            '<text x="%d" y="%d" font-size="12" font-weight="600" fill="%s" '
            'font-family="ui-monospace,monospace">%s</text>'
            % (x + 15, y + 24, _INK, _html.escape(_fit_px(tbl or nid, TEXT_BUDGET, 12)))
        )
        if ns:
            out.append(
                '<text x="%d" y="%d" font-size="10" fill="%s" '
                'font-family="ui-monospace,monospace">%s</text>'
                % (x + 15, y + 42, _SUB, _html.escape(_fit_px(ns, TEXT_BUDGET, 10)))
            )
        sub = famlabel + ("  ·  ROOT" if is_root else "")
        out.append(
            '<text x="%d" y="%d" font-size="10" fill="%s">%s</text>'
            % (x + 15, y + 58, _SUB, _html.escape(sub))
        )
        out.append("</g>")
        out.append("</g>")

    out.append("</svg>")
    return "".join(out), W, H


_LINEAGE_CSS = """
  :root{--muted:#5A6472;--hair:#DDE1DE}
  html,body{margin:0;padding:0;background:#fff;font-family:system-ui,-apple-system,sans-serif}
  .hdr{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;
       padding:9px 14px;background:#1B2430;color:#fff;font-size:13px}
  .hdr .title{font-weight:600}
  .hdr .meta{color:#9AA3AD;font-size:11px}
  .bar{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:7px 14px;
       background:#F6F7F5;border-bottom:1px solid var(--hair);font-size:12px}
  .bar button{font-size:12px;padding:3px 11px;border:1px solid #cbd5e1;background:#fff;
       border-radius:5px;cursor:pointer;color:#33404E}
  .bar button:hover{background:#eef0ed}
  .bar .hint{color:#64748b}
  /* focus/pin 중인 자산의 full asset_id 표시 — 카드는 잘리므로 정확한 값은 여기서 보장 */
  /* 폭 제한을 두지 않는다 — asset_id 를 토큰 중간에서 접지 않고, 좁을 때는 .bar 의
     flex-wrap 이 범례를 다음 줄로 내린다. */
  .bar .cur{font-family:ui-monospace,monospace;font-size:11px;color:#33404E;
       overflow-wrap:anywhere}
  .bar .cur .pin{color:#2C5686;font-weight:600}
  .bar .cur .esc{color:#8A94A2}
  .legend{display:flex;gap:6px 14px;flex-wrap:wrap;color:var(--muted);font-size:11px;
       margin-left:auto;font-family:ui-monospace,monospace;align-items:center}
  .legend .k{display:inline-flex;align-items:center;gap:6px}
  .legend .sw{width:11px;height:11px;border-radius:3px;border:1.3px solid}
  .legend .ln{display:inline-block;width:16px;border-top:2.4px solid}
  .canvas{overflow:auto;
    background:
      linear-gradient(#fafafa,#fafafa),
      repeating-linear-gradient(0deg,transparent,transparent 23px,#f1f5f9 24px),
      repeating-linear-gradient(90deg,transparent,transparent 23px,#f1f5f9 24px);
    background-blend-mode:multiply}
  #lin{display:block}
  #lin .wire{transition:opacity .16s,stroke-width .16s}
  #lin.dim .wire{opacity:.08}
  #lin.dim .wire.hot{opacity:1;stroke-width:2.6}
  #lin .node-g{transition:opacity .16s}
  #lin.dim .node-g:not(.adj){opacity:.2}
  #lin .node-g .ncard{transition:filter .16s,stroke .16s}
  #lin .node-g.adj .ncard{stroke:#2C5686;stroke-width:1.8;filter:drop-shadow(0 3px 9px rgba(27,36,48,.14))}
  /* 고정(pin) — hover 강조(.adj)와 구분되게 이중 링. dim 상태에서도 항상 선명하게 남는다 */
  #lin .node-g.pinned .ncard{stroke:#2C5686;stroke-width:2.6;
       filter:drop-shadow(0 4px 10px rgba(27,36,48,.18))}
  #lin.dim .node-g.pinned{opacity:1}
  #lin .node-g{cursor:pointer}
  #lin .node-g:focus{outline:none}
  #lin .node-g:focus-visible .ncard{stroke:#1F3A5F;stroke-width:2.4}
  #lin .node-g:focus-visible{outline:2px solid #2C5686;outline-offset:2px}
  .elabel{paint-order:stroke;stroke:#fff;stroke-width:3px}
  /* column 모드 하단 컬럼 매핑표. 카드 SVG 재작성 때 누락돼 스타일 없이 렌더되던 것을
     복원하고, 색은 카드 accent(#2C5686/#1F3A5F)에 맞춰 한 벌로 통일했다. */
  #col-table{padding:16px 24px;background:#F6F7F5;border-top:1px solid var(--hair)}
  #col-table details{margin-bottom:14px;background:#fff;border:1px solid var(--hair);
       border-radius:8px;padding:8px 14px}
  #col-table summary{cursor:pointer;font-size:13px;padding:4px 0;color:#33404E}
  #col-table summary b{color:#1F3A5F;font-family:ui-monospace,monospace}
  #col-table table{width:100%;border-collapse:collapse;margin-top:8px;font-size:12px;
       font-family:ui-monospace,monospace}
  #col-table th,#col-table td{text-align:left;padding:6px 10px;
       border-bottom:1px solid #F1F4F1}
  #col-table th{background:#FAFBFA;font-weight:600;color:#556072}
  #col-table tr:hover td{background:#FAFBFA}
  #col-table details.fallback{border-color:#D8C08A;background:#FCFAF4}
  #col-table details.fallback summary b{color:#7A5B18}
  #col-table .badge-fallback{display:inline-block;padding:1px 6px;border-radius:4px;
       background:#EFE2C4;color:#7A5B18;font-size:11px;font-weight:600}
  #col-table td.muted{color:#98A1AC;font-style:italic}
  @media (prefers-reduced-motion:reduce){
    #lin .wire,#lin .node-g,#lin .node-g .ncard{transition:none}
  }
"""

_LINEAGE_LEGEND = (
    '<span class="legend">'
    '<span class="k"><span class="sw" style="background:#fff;border-color:#DDE2DE;border-left:3px solid #1F3A5F"></span>BQ</span>'
    '<span class="k"><span class="sw" style="background:#fff;border-color:#DDE2DE;border-left:3px solid #A9741F"></span>MySQL</span>'
    '<span class="k"><span class="sw" style="background:#fff;border-color:#DDE2DE;border-left:3px solid #2C6E63"></span>Looker</span>'
    '<span class="k"><span class="sw" style="background:#fff;border-color:#DDE2DE;border-left:3px solid #6C4E97"></span>예약쿼리</span>'
    '<span class="k"><span class="sw" style="background:#fff;border-color:#DDE2DE;border-left:3px solid #7D6B5D"></span>컨테이너</span>'
    '<span class="k"><span class="sw" style="background:#fff;border-color:#DDE2DE;border-left:3px solid #8C3B4A"></span>Kafka</span>'
    '<span class="k"><span class="sw" style="background:#fff;border-color:#DDE2DE;border-left:3px solid #4F6D8F"></span>GCS</span>'
    '<span class="k"><span class="sw" style="background:#fff;border-color:#DDE2DE;border-left:3px solid #5E7A3A"></span>ES</span>'
    '<span class="k"><span class="ln" style="border-color:#7E97B4"></span>bq_query</span>'
    '<span class="k"><span class="ln" style="border-color:#C6A25F"></span>embulk</span>'
    '<span class="k"><span class="ln" style="border-color:#A394C4"></span>scheduled_query</span>'
    '<span class="k"><span class="ln" style="border-color:#7FAEA5"></span>looker</span>'
    '<span class="k"><span class="ln" style="border-color:#C79A9F"></span>logstash</span>'
    '<span class="k"><span class="ln" style="border-color:#93AFC8"></span>kafka_connect</span>'
    '<span class="k"><span class="ln" style="border-color:#A3B58A"></span>log_load</span>'
    "</span>"
)

_LINEAGE_TEMPLATE = (
    "<!doctype html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
    "<style>__CSS__</style></head><body>"
    "<div class=\"hdr\"><span class=\"title\">Lineage Graph</span>"
    "<span class=\"meta\">노드 __NODEC__ · 엣지 __EDGEC__</span></div>"
    "<div class=\"bar\">"
    "<button id=\"zfit\">Fit</button><button id=\"zin\">+</button><button id=\"zout\">−</button>"
    "<span class=\"cur\" id=\"cur\" aria-live=\"polite\">"
    "<span class=\"hint\">노드에 올리면 연결된 관계만 강조 · 클릭하면 고정</span></span>"
    "__LEGEND__"
    "</div>"
    "<div class=\"canvas\" id=\"canvas\">__SVG__</div>"
    "__COLS__"
    "<script>"
    "(function(){"
    "var svg=document.getElementById('lin');"
    "var canvas=document.getElementById('canvas');"
    "var baseW=__BASEW__,baseH=__BASEH__,z=1;"
    "var cur=document.getElementById('cur');var HINT=cur.innerHTML;"
    "var userZoomed=false;"
    "function apply(){svg.style.width=(baseW*z)+'px';svg.style.height=(baseH*z)+'px';}"
    "function fit(){var cw=canvas.clientWidth-4;if(cw<=0)return;"
    "z=Math.min(1,cw/baseW);if(z<0.15)z=0.15;apply();}"
    "document.getElementById('zin').onclick=function(){userZoomed=true;z=Math.min(3,z*1.2);apply();};"
    "document.getElementById('zout').onclick=function(){userZoomed=true;z=Math.max(0.15,z/1.2);apply();};"
    "document.getElementById('zfit').onclick=function(){userZoomed=false;fit();};"
    "function esc(v){return (window.CSS&&CSS.escape)?CSS.escape(v):v;}"
    "function nodeOf(id){return svg.querySelector('.node-g[data-id=\"'+esc(id)+'\"]');}"
    # hover(일시) 와 pin(고정) 을 분리한 상태 렌더러. mouseleave 는 pin 을 지우지 않는다.
    "var hoverId=null,pinnedId=null;"
    "function clear(){svg.classList.remove('dim');"
    "svg.querySelectorAll('.hot').forEach(function(e){e.classList.remove('hot');});"
    "svg.querySelectorAll('.adj').forEach(function(e){e.classList.remove('adj');});}"
    "function mark(id){"
    "svg.classList.add('dim');"
    "svg.querySelectorAll('.wire').forEach(function(w){"
    "if(w.getAttribute('data-from')===id||w.getAttribute('data-to')===id)w.classList.add('hot');});"
    "var self=nodeOf(id);if(self)self.classList.add('adj');"
    "svg.querySelectorAll('.wire.hot').forEach(function(w){"
    "var o=w.getAttribute('data-from')===id?w.getAttribute('data-to'):w.getAttribute('data-from');"
    "var g=nodeOf(o);if(g)g.classList.add('adj');});"
    "}"
    "function paint(){"
    "clear();"
    "svg.querySelectorAll('.node-g').forEach(function(g){"
    "var on=g.getAttribute('data-id')===pinnedId;"
    "g.classList.toggle('pinned',on);g.setAttribute('aria-pressed',on?'true':'false');});"
    "var act=hoverId||pinnedId;"
    "if(act)mark(act);"
    "if(hoverId&&hoverId!==pinnedId){cur.textContent=hoverId;}"
    "else if(pinnedId){cur.innerHTML='<span class=\"pin\">고정</span> '"
    "+pinnedId.replace(/[&<>]/g,function(c){return c==='&'?'&amp;':c==='<'?'&lt;':'&gt;';})"
    "+' <span class=\"esc\">· Esc 해제</span>';}"
    "else{cur.innerHTML=HINT;}"
    "}"
    "function toggle(id){pinnedId=(pinnedId===id)?null:id;paint();}"
    "svg.querySelectorAll('.node-g').forEach(function(g){"
    "var id=g.getAttribute('data-id');"
    "g.addEventListener('mouseenter',function(){hoverId=id;paint();});"
    "g.addEventListener('mouseleave',function(){if(hoverId===id)hoverId=null;paint();});"
    "g.addEventListener('focus',function(){hoverId=id;paint();});"
    "g.addEventListener('blur',function(){if(hoverId===id)hoverId=null;paint();});"
    "g.addEventListener('click',function(ev){ev.stopPropagation();toggle(id);});"
    "g.addEventListener('keydown',function(ev){"
    "if(ev.key==='Enter'||ev.key===' '||ev.key==='Spacebar'){ev.preventDefault();"
    "ev.stopPropagation();toggle(id);}});});"
    # 배경 클릭 / Esc → 고정 해제. 툴바·컬럼표 클릭은 대상이 아니다.
    "canvas.addEventListener('click',function(){pinnedId=null;hoverId=null;paint();});"
    "document.addEventListener('keydown',function(ev){"
    "if(ev.key==='Escape'&&pinnedId){pinnedId=null;paint();}});"
    # 초기 측정이 0폭이거나 Desktop 채팅 폭이 바뀌어도 다시 맞춘다(수동 줌 중에는 유지).
    "if(window.ResizeObserver){new ResizeObserver(function(){if(!userZoomed)fit();})"
    ".observe(canvas);}"
    "setTimeout(fit,30);"
    "})();"
    "</script>"
    "</body></html>"
)


def build_lineage_html(
    graph: dict[str, Any],
    *,
    height: int = 600,
    direction: str = "LR",
    diagnostic: bool = False,
) -> str:
    """리포트 스타일 카드형 lineage 그래프의 self-contained HTML 을 빌드.

    CDN 없이 인라인 SVG + CSS/JS 로 렌더한다. 노드 hover 시 연결된 엣지·인접 노드만
    강조된다. column 모드면 pair(src→dst) 별 1 엣지("N cols"/"매핑 미추적") + 아래에
    컬럼 매핑 표를 동봉한다.

    diagnostic=True 면 자가진단 HTML 반환 (Embed iframe 디버그용).
    height/direction 은 하위호환용 인자 (레이아웃은 depth/side 기반 자동 배치).
    """
    if diagnostic:
        return build_diagnostic_html()

    nodes = graph["nodes"]
    root_id = graph["root"]
    # 끝점이 nodes 에 없는 엣지는 그리지 않는다 — 레이아웃이 노드 위치를 못 찾아
    # KeyError 로 도구 전체가 실패하는 것을 막는 2차 방어선(1차는 lineage.py 탐색).
    node_ids = {n["id"] for n in nodes}
    graph = {
        **graph,
        "edges": [e for e in graph["edges"] if e["src"] in node_ids and e["dst"] in node_ids],
    }
    is_column_mode = any(
        "src_column" in e or "dst_column" in e for e in graph["edges"]
    )

    if is_column_mode:
        pair_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for e in graph["edges"]:
            pair_groups[(e["src"], e["dst"])].append(e)
        svg_edges: list[dict[str, Any]] = []
        for (src, dst), es in pair_groups.items():
            fallback_only = all(x.get("fallback") for x in es)
            tracked = [x for x in es if not x.get("fallback")]
            svg_edges.append(
                {
                    "src": src,
                    "dst": dst,
                    "relation": "column",
                    "fallback": fallback_only,
                    "label": "매핑 미추적" if fallback_only else ("%d cols" % len(tracked)),
                }
            )
    else:
        svg_edges = [
            {"src": e["src"], "dst": e["dst"], "relation": e.get("relation", "bq_query")}
            for e in graph["edges"]
        ]

    svg_markup, base_w, base_h = _svg_lineage(
        nodes, svg_edges, root_id, col_mode=is_column_mode
    )
    columns_table_html = build_columns_table_html(graph) if is_column_mode else ""

    doc = _LINEAGE_TEMPLATE
    doc = doc.replace("__CSS__", _LINEAGE_CSS)
    doc = doc.replace("__LEGEND__", _LINEAGE_LEGEND)
    doc = doc.replace("__NODEC__", str(len(nodes)))
    # column 모드는 pair 로 접어 그리므로 raw 엣지 수를 쓰면 헤더가 그림과 어긋난다
    # (예: pair 2개를 그리고 "엣지 14" 로 표시).
    if is_column_mode:
        edge_count = "%d (컬럼 매핑 %d)" % (len(svg_edges), len(graph["edges"]))
    else:
        edge_count = str(len(graph["edges"]))
    doc = doc.replace("__EDGEC__", edge_count)
    doc = doc.replace("__BASEW__", str(base_w))
    doc = doc.replace("__BASEH__", str(base_h))
    doc = doc.replace("__SVG__", svg_markup)
    # __COLS__ 는 SVG/JS 이후에 치환 (컬럼표 HTML 안의 문자열이 앞 토큰과 충돌하지 않도록)
    doc = doc.replace("__COLS__", columns_table_html)
    return doc
