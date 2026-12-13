"""discovery_who_uses 페이지."""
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
from dashboards.pages._helpers import human_bytes, short
from discovery.usage import who_uses as who_uses_tool


@mcp.tool(app=True)
def discovery_who_uses(
    asset_id: str = "", since_days: int = 30, limit: int = 20
) -> PrefabApp:
    """자산을 referenced_tables 로 참조한 사용자 TOP N (호출 횟수 기준).

    Args:
        asset_id: 자산 ID (prod-project.dataset.table 형식).
        since_days: 최근 N일 (기본 30).
        limit: 최대 행 수 (기본 20).
    """
    with PrefabApp(title=f"Who uses: {asset_id}") as app:
        if not asset_id:
            with Card():
                with CardHeader():
                    CardTitle("Who Uses")
                    Muted("asset_id 인자를 전달하세요.")
            return app

        rows = who_uses_tool(asset_id=asset_id, since_days=since_days, limit=limit)

        with Card():
            with CardHeader():
                CardTitle(f"사용자 TOP {limit}")
                Muted(f"{asset_id}  ·  최근 {since_days}일")
            with CardContent():
                with Row(gap=4):
                    Metric(label="사용자 수", value=str(len(rows)))
                    Metric(
                        label="총 호출",
                        value=str(sum(int(r.get("job_count") or 0) for r in rows)),
                    )

        if not rows:
            Muted("기간 내 이 자산을 참조한 사용자가 없습니다.")
        else:
            with Table():
                with TableHeader():
                    with TableRow():
                        TableHead("사용자")
                        TableHead("호출 수")
                        TableHead("스캔량")
                        TableHead("최근 사용")
                with TableBody():
                    for r in rows:
                        with TableRow():
                            TableCell(r.get("user_email") or "-")
                            TableCell(str(r.get("job_count") or 0))
                            TableCell(human_bytes(r.get("total_bytes")))
                            TableCell(short(r.get("last_used_at")))
    return app
