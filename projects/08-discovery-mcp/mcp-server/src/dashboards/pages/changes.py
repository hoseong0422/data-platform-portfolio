"""discovery_recent_changes 페이지."""
from __future__ import annotations

from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    Badge,
    Card,
    CardContent,
    CardHeader,
    CardTitle,
    Column,
    H3,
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
from dashboards.pages._helpers import short
from discovery.changes import recent_changes


@mcp.tool(app=True)
def discovery_recent_changes(
    since_days: int = 7, limit: int = 50
) -> PrefabApp:
    """최근 N일 동안 변경된 자산 + 컬럼 변경 이력.

    Args:
        since_days: 며칠 이내 변경분을 볼지 (기본 7).
        limit: 각 섹션 최대 행 수 (기본 50).
    """
    data = recent_changes(since_days=since_days, limit=limit)
    assets = data["assets_modified"]
    history = data["column_changes"]

    with PrefabApp(title="최근 변경 자산") as app:
        with Card():
            with CardHeader():
                CardTitle(f"최근 {since_days}일 변경")
                Muted(f"limit={limit}")
            with CardContent():
                with Row(gap=4):
                    Metric(label="변경된 자산", value=str(len(assets)))
                    Metric(label="컬럼 변경 이벤트", value=str(len(history)))

        with Tabs():
            with Tab(title=f"자산 ({len(assets)})"):
                if not assets:
                    Muted("기간 내 변경된 자산 없음")
                else:
                    with Table():
                        with TableHeader():
                            with TableRow():
                                TableHead("자산 ID")
                                TableHead("타입")
                                TableHead("이름")
                                TableHead("최근 수정")
                        with TableBody():
                            for r in assets:
                                with TableRow():
                                    TableCell(r["asset_id"])
                                    with TableCell():
                                        Badge(r.get("asset_type") or "-", variant="default")
                                    TableCell(r.get("display_name") or "-")
                                    TableCell(short(r.get("last_modified_at")))
            with Tab(title=f"컬럼 변경 ({len(history)})"):
                if not history:
                    Muted("기간 내 컬럼 변경 없음")
                else:
                    with Table():
                        with TableHeader():
                            with TableRow():
                                TableHead("시각")
                                TableHead("자산")
                                TableHead("컬럼")
                                TableHead("변경")
                                TableHead("Before")
                                TableHead("After")
                                TableHead("사용자")
                        with TableBody():
                            for h in history:
                                with TableRow():
                                    TableCell(short(h.get("observed_at")))
                                    TableCell(h["asset_id"])
                                    TableCell(h["column_name"])
                                    with TableCell():
                                        Badge(h["change_type"], variant="warning")
                                    TableCell(short(h.get("before_value"), 30))
                                    TableCell(short(h.get("after_value"), 30))
                                    TableCell(h.get("evidence_user") or "-")
    return app
