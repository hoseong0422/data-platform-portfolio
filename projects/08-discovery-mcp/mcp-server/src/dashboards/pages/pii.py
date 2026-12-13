"""discovery_pii_candidates 페이지."""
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
from dashboards.pages._helpers import short
from discovery.pii import pii_candidates as pii_tool

_STATUS_VARIANT = {
    "candidate": "warning",
    "confirmed": "destructive",
    "dismissed": "secondary",
}


@mcp.tool(app=True)
def discovery_pii_candidates(
    status: str = "candidate", pattern: str = "", limit: int = 200
) -> PrefabApp:
    """PII 후보 컬럼 목록.

    Args:
        status: 'candidate' | 'confirmed' | 'dismissed' | 'all' (기본 candidate).
        pattern: 매칭 패턴명 (예: 'email', 'phone'). 빈 문자열이면 전체.
        limit: 최대 행 수 (기본 200).
    """
    rows = pii_tool(
        status=status, pattern=pattern or None, limit=limit
    )

    with PrefabApp(title=f"PII 후보 ({status})") as app:
        with Card():
            with CardHeader():
                CardTitle(f"PII 후보 — {status}")
                meta = f"limit={limit}"
                if pattern:
                    meta += f"  ·  pattern='{pattern}'"
                Muted(meta)
            with CardContent():
                with Row(gap=4):
                    Metric(label="컬럼 수", value=str(len(rows)))

        if not rows:
            Muted("결과 없음")
        else:
            with Table():
                with TableHeader():
                    with TableRow():
                        TableHead("자산 ID")
                        TableHead("컬럼")
                        TableHead("패턴")
                        TableHead("상태")
                        TableHead("검토자")
                        TableHead("최근 감지")
                with TableBody():
                    for r in rows:
                        with TableRow():
                            TableCell(r["asset_id"])
                            TableCell(r["column_name"])
                            TableCell(r.get("matched_pattern") or "-")
                            with TableCell():
                                Badge(
                                    r.get("status") or "-",
                                    variant=_STATUS_VARIANT.get(r.get("status"), "default"),
                                )
                            TableCell(r.get("reviewer") or "-")
                            TableCell(short(r.get("last_detected_at")))
    return app
