"""discovery_cost_top 페이지."""
from __future__ import annotations

from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    Card,
    CardContent,
    CardHeader,
    CardTitle,
    Metric,
    Muted,
    Row,
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
)

from dashboards.server import mcp
from dashboards.pages._helpers import human_bytes
from discovery.cost import cost_top as cost_top_tool


@mcp.tool(app=True)
def discovery_cost_top(since_days: int = 30, limit: int = 20) -> PrefabApp:
    """비용 상위 자산 TOP N (스캔 바이트 합계 기준, cache_hit 제외).

    Args:
        since_days: 최근 N일 (기본 30).
        limit: 최대 행 수 (기본 20).
    """
    rows = cost_top_tool(since_days=since_days, limit=limit)
    total_bytes = sum(int(r.get("total_bytes") or 0) for r in rows)

    with PrefabApp(title=f"비용 상위 자산 TOP {limit}") as app:
        with Card():
            with CardHeader():
                CardTitle(f"비용 상위 자산 TOP {limit}")
                Muted(f"최근 {since_days}일  ·  cache_hit 제외")
            with CardContent():
                with Row(gap=4):
                    Metric(label="자산 수", value=str(len(rows)))
                    Metric(label="합산 스캔량", value=human_bytes(total_bytes))

        if not rows:
            Muted("기간 내 데이터 없음")
        else:
            with Table():
                with TableHeader():
                    with TableRow():
                        TableHead("#")
                        TableHead("자산 ID")
                        TableHead("스캔량")
                        TableHead("호출 수")
                        TableHead("사용자 수")
                with TableBody():
                    for i, r in enumerate(rows, 1):
                        with TableRow():
                            TableCell(str(i))
                            TableCell(r["asset_id"])
                            TableCell(human_bytes(r.get("total_bytes")))
                            TableCell(str(r.get("job_count") or 0))
                            TableCell(str(r.get("distinct_users") or 0))
    return app
