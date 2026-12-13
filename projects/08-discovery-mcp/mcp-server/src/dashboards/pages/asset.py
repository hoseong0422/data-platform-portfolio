"""discovery_get_asset 페이지."""
from __future__ import annotations

from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    Badge,
    Card,
    CardContent,
    CardHeader,
    CardTitle,
    Code,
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
from dashboards.pages._helpers import owners_text, short
from discovery.asset import get_asset


@mcp.tool(app=True)
def discovery_get_asset(
    asset_id: str = "", history_limit: int = 50
) -> PrefabApp:
    """자산 상세 + 컬럼 + 변경 이력 + 최근 lineage.

    Args:
        asset_id: 자산 ID (예: prod-project.dataset.table).
        history_limit: 컬럼 변경 이력 최대 행 수.
    """
    if not asset_id:
        with PrefabApp(title="자산 상세") as empty:
            with Card():
                with CardHeader():
                    CardTitle("자산 상세")
                    Muted("asset_id 인자를 전달하세요. 예) prod-project.service-c_ads.reward_log_20260429")
        return empty

    data = get_asset(asset_id, history_limit=history_limit)
    asset = data["asset"]
    columns = data["columns"]
    history = data["column_history"]
    lineage_recent = data["lineage_recent"]

    with PrefabApp(title=f"자산: {asset_id}") as app:
        if not asset:
            with Card():
                with CardHeader():
                    CardTitle(asset_id)
                    Muted("카탈로그에서 찾을 수 없는 자산입니다.")
            return app

        with Card():
            with CardHeader():
                with Row(gap=2):
                    CardTitle(asset.get("display_name") or asset_id)
                    Badge(asset.get("asset_type") or "-", variant="default")
                Muted(asset_id)
            with CardContent():
                with Row(gap=4):
                    Metric(label="컬럼 수", value=str(len(columns)))
                    Metric(label="변경 이력", value=str(len(history)))
                    Metric(label="최근 lineage", value=str(len(lineage_recent)))
                if asset.get("description"):
                    Muted(str(asset["description"]))
                with Row(gap=2):
                    Muted(
                        "Owners: "
                        + owners_text(
                            asset.get("owners"),
                            asset.get("owner_basis"),
                            asset.get("owner_source"),
                        )
                    )
                    Muted(f"최근 수정: {short(asset.get('last_modified_at'))}")
                    Muted(f"최초 인식: {short(asset.get('first_seen_at'))}")

        with Tabs():
            with Tab(title=f"컬럼 ({len(columns)})"):
                if not columns:
                    Muted("컬럼 정보 없음")
                else:
                    with Table():
                        with TableHeader():
                            with TableRow():
                                TableHead("#")
                                TableHead("컬럼")
                                TableHead("타입")
                                TableHead("Null")
                                TableHead("설명")
                        with TableBody():
                            for c in columns:
                                with TableRow():
                                    TableCell(str(c.get("ordinal_position") or "-"))
                                    TableCell(c["column_name"])
                                    TableCell(c.get("data_type") or "-")
                                    TableCell(c.get("is_nullable") or "-")
                                    TableCell(c.get("description") or "")
            with Tab(title=f"변경 이력 ({len(history)})"):
                if not history:
                    Muted("변경 이력 없음")
                else:
                    with Table():
                        with TableHeader():
                            with TableRow():
                                TableHead("시각")
                                TableHead("컬럼")
                                TableHead("변경")
                                TableHead("Before")
                                TableHead("After")
                                TableHead("사용자")
                        with TableBody():
                            for h in history:
                                with TableRow():
                                    TableCell(short(h.get("observed_at")))
                                    TableCell(h["column_name"])
                                    with TableCell():
                                        Badge(h["change_type"], variant="warning")
                                    TableCell(short(h.get("before_value"), 30))
                                    TableCell(short(h.get("after_value"), 30))
                                    TableCell(h.get("evidence_user") or "-")
            with Tab(title=f"최근 Lineage ({len(lineage_recent)})"):
                if not lineage_recent:
                    Muted("최근 lineage 없음")
                else:
                    with Table():
                        with TableHeader():
                            with TableRow():
                                TableHead("시각")
                                TableHead("Src")
                                TableHead("Dst")
                                TableHead("관계")
                                TableHead("사용자")
                        with TableBody():
                            for l in lineage_recent:
                                with TableRow():
                                    TableCell(short(l.get("observed_at")))
                                    TableCell(l.get("src_asset_id") or "-")
                                    TableCell(l.get("dst_asset_id") or "-")
                                    with TableCell():
                                        Badge(l.get("relation") or "-", variant="default")
                                    TableCell(l.get("user_email") or "-")
    return app
