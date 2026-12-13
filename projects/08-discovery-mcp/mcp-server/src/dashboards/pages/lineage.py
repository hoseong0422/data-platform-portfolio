"""discovery_lineage 페이지 — cytoscape 인터랙티브 그래프 + 엣지/노드 표."""
from __future__ import annotations

from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    Alert,
    AlertDescription,
    AlertTitle,
    Badge,
    Card,
    CardContent,
    CardHeader,
    CardTitle,
    Embed,
    Metric,
    Muted,
    Row,
    Tab,
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
    Tabs,
)

from dashboards.server import mcp
from discovery.copy_box_html import build_copy_box_html
from discovery.lineage import find_siblings
from discovery.lineage import lineage as lineage_tool
from discovery.lineage_html import build_columns_table_html, build_lineage_html

# 비개발자 사용자가 신경 쓰지 않아도 되는 안정적 default 값.
# 필요 시 향후 고급 옵션으로 다시 노출 가능.
_CONFIDENCE_MIN = 0.7
_SINCE_DAYS = 90


@mcp.tool(app=True)
def discovery_lineage(
    asset_id: str = "",
    direction: str = "both",
    depth: int = 2,
    columns: bool = False,
) -> PrefabApp:
    """자산(테이블)의 데이터 lineage 그래프를 그립니다.

    "X 테이블 리니지 그려줘" 처럼 자연어로 호출 가능. 일자별 샤딩 테이블
    (`{prefix}_YYYYMMDD`) 은 자동으로 그룹 자산 (`{prefix}_*`) 으로 정규화됩니다.

    **중요 (disambiguation):** 사용자가 dataset 없이 테이블 이름만 (예:
    `reward_log_20260425`, `revenue_monitoring_admin_data_v1`) 말한 경우, 같은 이름이
    여러 dataset 에 존재할 수 있습니다. 이 도구를 호출하기 전에 `discovery_search`
    로 후보를 먼저 확인하고, 후보가 2개 이상이면 사용자에게 어느 자산인지 확인 받은 후
    fully-qualified ID (`project.dataset.table`) 로 호출하세요. 사용자가 이미
    fully-qualified ID 또는 dataset 을 명시한 경우 곧바로 호출해도 됩니다.

    Args:
        asset_id: 자산 ID (예: `prod-project.partner_center.mart_partner_status_revenue`).
            반드시 `project.dataset.table` 형식. leaf 만 받지 않습니다.
        direction: 'up' (상류만), 'down' (하류만), 'both' (양방향, 기본값).
        depth: 탐색 깊이 1~5 (기본 2).
        columns: True 이면 컬럼 단위 lineage. "컬럼 리니지" 요청 시에 사용.
    """
    # css_class=max-w-none w-full — prefab-ui 기본 `.pf-app-root {max-width:64rem}`
    # 제약 해제. stylesheets 옵션은 MCP wire 에 안 실려 css_class 만 가능.
    # 전체화면 자동 전환 (RequestDisplayMode) 은 사용자 요청으로 제거 —
    # Claude Desktop 채팅 인라인으로만 표시.
    with PrefabApp(
        title=f"Lineage: {asset_id}",
        css_class="max-w-none w-full",
    ) as app:
        if not asset_id:
            with Card():
                with CardHeader():
                    CardTitle("Lineage")
                    Muted("asset_id 인자를 전달하세요.")
            return app

        graph = lineage_tool(
            asset_id=asset_id,
            direction=direction,  # type: ignore[arg-type]
            depth=depth,
            columns=columns,
            confidence_min=_CONFIDENCE_MIN,
            since_days=_SINCE_DAYS,
        )

        # 동일 leaf name 이 다른 dataset 에 있는 경우 후보 카드.
        # 예: `prod-project.A.reward_log_*` root 일 때 `B.reward_log_*` 가 있으면
        # 사용자가 다른 dataset 의 동일 그룹을 시도해볼 수 있게 안내.
        # graph["root"] 는 shard → `_*` 로 정규화된 그룹 자산이므로 사용자 입력
        # `reward_log_20260425` 가 들어와도 sibling 매칭이 정확해진다.
        siblings = find_siblings(graph["root"])
        if siblings:
            with Card():
                with CardHeader():
                    CardTitle(f"동일 이름 후보 ({len(siblings)})")
                    Muted(
                        "동일한 자산 이름이 다른 dataset 에도 존재합니다. "
                        "다른 dataset 의 lineage 를 보려면 아래 문장을 복사해서 보내세요."
                    )
                with CardContent():
                    for sib in siblings:
                        Embed(
                            html=build_copy_box_html(
                                f"{sib} 의 lineage 그려줘"
                                + (" depth=1 컬럼 단위로" if columns else ""),
                                height=90,
                            ),
                            width="100%",
                            height="110px",
                            sandbox="allow-scripts allow-same-origin",
                        )

        with Card():
            with CardHeader():
                CardTitle("Lineage Graph")
                Muted(
                    f"root={graph['root']}  ·  direction={direction}  ·  depth={depth}"
                    f"  ·  columns={columns}  ·  최근 {_SINCE_DAYS}일"
                )
            with CardContent():
                with Row(gap=4):
                    Metric(label="노드", value=str(len(graph["nodes"])))
                    Metric(label="엣지", value=str(len(graph["edges"])))
                    Metric(label="도달 depth", value=str(graph["depth_reached"]))
                if graph["truncated"]:
                    with Alert(variant="warning"):
                        AlertTitle("결과가 잘렸습니다")
                        AlertDescription(
                            "노드 200 / 엣지 1000 상한에 도달했습니다. "
                            "depth 또는 direction 을 좁혀서 다시 호출하세요."
                        )

        with Tabs():
            with Tab(title="그래프"):
                if not graph["edges"]:
                    Muted("엣지가 없습니다 (이 자산은 lineage 가 비어있거나, depth 를 늘려보세요).")
                else:
                    Embed(
                        html=build_lineage_html(graph, height=1300),
                        width="100%",
                        height="1400px",
                        sandbox="allow-scripts allow-same-origin",
                    )
            with Tab(title=f"엣지 ({len(graph['edges'])})"):
                if not graph["edges"]:
                    Muted("엣지 없음")
                else:
                    with Table():
                        with TableHeader():
                            with TableRow():
                                TableHead("Src")
                                TableHead("Dst")
                                TableHead("관계")
                                if columns:
                                    TableHead("Src Col")
                                    TableHead("Dst Col")
                                    TableHead("Conf")
                        with TableBody():
                            for e in graph["edges"]:
                                with TableRow():
                                    TableCell(e["src"])
                                    TableCell(e["dst"])
                                    with TableCell():
                                        Badge(e["relation"], variant="default")
                                    if columns:
                                        TableCell(e.get("src_column") or "-")
                                        TableCell(e.get("dst_column") or "-")
                                        c = e.get("confidence")
                                        TableCell(f"{c:.2f}" if c is not None else "-")
            with Tab(title=f"노드 ({len(graph['nodes'])})"):
                with Table():
                    with TableHeader():
                        with TableRow():
                            TableHead("Asset ID")
                            TableHead("Depth")
                    with TableBody():
                        for n in graph["nodes"]:
                            with TableRow():
                                TableCell(n["id"])
                                TableCell(str(n["depth"]))

        # ── 컬럼 lineage 표 (항상 동반 렌더) ────────────────────────────
        # 테이블 단위 lineage 일 때도 root 의 직접 연결 (depth 1) 컬럼 매핑을
        # 추가 조회해서 그래프 아래에 표로 같이 보여준다.
        if graph["edges"] and not columns:
            col_graph = lineage_tool(
                asset_id=asset_id,
                direction=direction,  # type: ignore[arg-type]
                depth=1,
                columns=True,
                confidence_min=_CONFIDENCE_MIN,
                since_days=_SINCE_DAYS,
            )
            with Card():
                with CardHeader():
                    CardTitle("컬럼 리니지")
                    Muted(
                        f"root={col_graph['root']} 의 직접 연결 (depth 1) 컬럼 매핑. "
                        "매핑 미추적 pair 는 source 컬럼 목록만 표시됩니다."
                    )
                with CardContent():
                    col_table = build_columns_table_html(col_graph, standalone=True)
                    if not col_table:
                        Muted("컬럼 단위 lineage 가 없습니다 (sqlglot 매핑 미추적 자산).")
                    else:
                        # pair 헤더 + 행 수 기반 높이 추정, 1000px 상한 (초과 시 iframe 스크롤).
                        n_pairs = len({(e["src"], e["dst"]) for e in col_graph["edges"]})
                        n_rows = len(col_graph["edges"])
                        est = 40 + n_pairs * 75 + n_rows * 30
                        Embed(
                            html=col_table,
                            width="100%",
                            height=f"{min(est, 1000)}px",
                            sandbox="allow-scripts allow-same-origin",
                        )

    return app
