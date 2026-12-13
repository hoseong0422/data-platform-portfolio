"""discovery_search 페이지."""
from __future__ import annotations

from prefab_ui.app import PrefabApp
from prefab_ui.components import (
    Badge,
    Card,
    CardContent,
    CardHeader,
    CardTitle,
    Column,
    Muted,
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
)

from dashboards.server import mcp
from dashboards.pages._helpers import join_owners, short
from discovery.search import owner_label_for_query, search as search_tool


@mcp.tool(app=True)
def discovery_search(query: str = "", limit: int = 20) -> PrefabApp:
    """카탈로그 자산 검색 (BQ SEARCH INDEX 기반).

    owner(만든 사람)로 찾을 때:
      - 이메일(예: hong.gildong@example.com)이나 영문 이름(hong_gildong, hong.gildong, gildong)으로 검색한다.
        한글 이름(홍길동)으로는 찾을 수 없다.
      - 검색어 전체가 이메일 1개이면 그 사람이 owner 인 자산을 먼저 보여 준다.
        이메일과 다른 단어를 섞은 검색(예: 'hong.gildong@example.com orders')은 지원하지 않는다.
        이메일만으로 검색한 뒤 결과에서 고른다.
      - owner 는 analytics-project BigQuery 테이블·샤딩 그룹에만 있다.
      - 한 사람의 자산이 많으면 limit 을 올린다.

    Args:
        query: 검색어. asset_id / display_name / description / tags / owners 매칭.
        limit: 최대 반환 행 수 (1..100, 기본 20).
    """
    results: list[dict] = []
    owner = owner_label_for_query(query) if query else None
    if query:
        results = search_tool(query=query, limit=limit)

    with PrefabApp(title="Discovery 자산 검색") as app:
        with Card():
            with CardHeader():
                CardTitle("Discovery 자산 검색")
                if query:
                    Muted(f"검색어: '{query}'  ·  {len(results)}건  ·  limit={limit}")
                    if owner:
                        Muted(f"owner '{owner}' 일치 자산을 먼저 표시")
                else:
                    Muted(
                        "BQ SEARCH INDEX (asset_id / display_name / description / tags / owners). "
                        "query 인자와 함께 호출하세요."
                    )
            with CardContent():
                with Column(gap=3):
                    if not query:
                        Muted("예) discovery_search(query='users')")
                    elif not results:
                        Muted(f"'{query}' 검색 결과가 없습니다.")
                    else:
                        with Table():
                            with TableHeader():
                                with TableRow():
                                    TableHead("자산 ID")
                                    TableHead("타입")
                                    TableHead("이름")
                                    TableHead("Owners")
                                    TableHead("최근 수정")
                            with TableBody():
                                for r in results:
                                    with TableRow():
                                        TableCell(r["asset_id"])
                                        with TableCell():
                                            Badge(
                                                r.get("asset_type") or "-",
                                                variant="default",
                                            )
                                        TableCell(r.get("display_name") or "-")
                                        TableCell(join_owners(r.get("owners")))
                                        TableCell(short(r.get("last_modified_at")))
    return app
