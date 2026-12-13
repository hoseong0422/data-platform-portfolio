"""discovery_staleness 페이지."""
from __future__ import annotations

from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    Badge,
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
from dashboards.pages._helpers import join_owners, short
from discovery.staleness import staleness as staleness_tool


@mcp.tool(app=True)
def discovery_staleness(threshold_days: int = 30, limit: int = 100) -> PrefabApp:
    """last_modified_at 기준 N일 이상 갱신 안 된 자산.

    Args:
        threshold_days: stale 판단 기준 (기본 30일).
        limit: 최대 행 수 (기본 100).
    """
    rows = staleness_tool(threshold_days=threshold_days, limit=limit)

    with PrefabApp(title=f"Stale 자산 (≥ {threshold_days}일)") as app:
        with Card():
            with CardHeader():
                CardTitle(f"Stale 자산 (≥ {threshold_days}일)")
                Muted("가장 오래 갱신 안 된 순")
            with CardContent():
                with Row(gap=4):
                    Metric(label="자산 수", value=str(len(rows)))

        if not rows:
            Muted(f"{threshold_days}일 이상 stale 한 자산 없음")
        else:
            with Table():
                with TableHeader():
                    with TableRow():
                        TableHead("자산 ID")
                        TableHead("타입")
                        TableHead("Owners")
                        TableHead("Stale (일)")
                        TableHead("최근 수정")
                with TableBody():
                    for r in rows:
                        with TableRow():
                            TableCell(r["asset_id"])
                            with TableCell():
                                Badge(r.get("asset_type") or "-", variant="default")
                            TableCell(join_owners(r.get("owners")))
                            TableCell(str(r.get("days_stale") or "-"))
                            TableCell(short(r.get("last_modified_at")))
    return app
