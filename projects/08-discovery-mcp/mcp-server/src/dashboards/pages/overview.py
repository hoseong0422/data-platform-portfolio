"""discovery_overview — CallTool 기반 인터랙티브 자산 드릴다운(Prefab UI).

단일 Prefab 앱 안에서 클릭만으로 3단계 탐색:
  소스(MySQL/BigQuery/Looker/Kafka/GCS/ES) 클릭 → 컨테이너(DB/Dataset/서비스/버킷/클러스터) 로드
  → 컨테이너 클릭 → 테이블 목록 로드.

⚠️ `ExpandableRow`(행 펼침)는 쓰지 않는다. Claude 클라이언트 호스트에서 `▶` 토글이
무반응이다(2026-08-19 실측). 서버가 만드는 앱 JSON 에는 `_detail` 이 정상 직렬화되고
같은 JSON·같은 CDN 렌더러(prefab-ui 0.19.1)를 브라우저에 직접 띄우면 펼침이 동작하므로
서버/렌더러 버그가 아니라 호스트 쪽 제약이다. 계층 드릴다운은 호스트에서 동작이 검증된
`SetState` + `If` 로만 구현한다.

각 클릭은 CallTool 로 데이터 도구(discovery_list_containers / discovery_list_tables)를
서버 호출하고 결과(RESULT)를 클라이언트 상태에 바인딩한다. 날짜 샤딩 개별 테이블은
제외되고 샤딩 그룹(`prefix_*`)으로만 노출된다. (Claude Desktop 인터랙션 동작 확인됨)
"""
from __future__ import annotations

from typing import Any

from prefab_ui.app import PrefabApp
from prefab_ui.actions import SetState
from prefab_ui.actions.mcp import CallTool, SendMessage
from prefab_ui.rx import RESULT, Rx
from prefab_ui.components.control_flow import If
from prefab_ui.components import (
    Button,
    Card,
    CardContent,
    CardHeader,
    CardTitle,
    Column,
    DataTable,
    DataTableColumn,
    Muted,
    Row,
)

from dashboards.server import mcp
from dashboards.pages._helpers import owner_basis_label
from discovery.asset import get_asset
from discovery.overview import list_container, overview as overview_tool

# source 인자 별칭 → 내부 source 키.
_SOURCE_ALIASES = {
    "db": "mysql",
    "mysql": "mysql",
    "bq": "bigquery",
    "bigquery": "bigquery",
    "looker": "looker",
    "kafka": "kafka",
    "topic": "kafka",
    "gcs": "gcs",
    "storage": "gcs",
    "es": "es",
    "elasticsearch": "es",
    "opensearch": "es",
}


def _resolve_source(value: str, sources: list[dict]) -> dict | None:
    norm = value.strip().lower()
    key = _SOURCE_ALIASES.get(norm, norm)
    for s in sources:
        if s["source"] == key or s["label"].lower() == norm:
            return s
    return None


# ---- 2단계 스코프 (소스마다 어휘와 계층이 다르다) ----

# BigQuery 는 project → dataset 2계층이라 프로젝트로 묶고, 프로젝트 행을 클릭하면
# 그 프로젝트의 데이터셋 표(2-1 카드)가 열린다. MySQL/Looker 는 계층이 없어 평면 목록 그대로다.
# noun = 2단계에서 고르는 대상, child_noun = 그 하위(2-1 카드) 대상.
# scope_kind 는 1단계 칩에 쓰는 영문 단위(container_kind 와 같은 계열).
_SCOPE_UI: dict[str, dict[str, Any]] = {
    "mysql": {"noun": "데이터 베이스", "child_noun": "테이블", "grouped": False},
    "bigquery": {
        "noun": "프로젝트", "child_noun": "데이터셋",
        "grouped": True, "scope_kind": "project",
    },
    "looker": {"noun": "데이터소스", "child_noun": "항목", "grouped": False},
    # 로그 파이프라인 자산 — 계층 없이 평면 목록
    "kafka": {"noun": "서비스", "child_noun": "토픽", "grouped": False},
    "gcs": {"noun": "버킷", "child_noun": "경로", "grouped": False},
    "es": {"noun": "클러스터", "child_noun": "인덱스", "grouped": False},
}

# 테이블 목록의 type 칸 표시 이름 (그 외 asset_type 은 원문 그대로)
_TYPE_LABEL = {
    "bq_sharded_group": "샤딩그룹",
    "kafka_topic": "토픽",
    "gcs_path": "GCS 경로",
    "es_index": "인덱스 패턴",
}
_SCOPE_DEFAULT: dict[str, Any] = {
    "noun": "컨테이너", "child_noun": "항목", "grouped": False,
}

# 4단계 자산 상세의 빈 상태. 초기 state 와 상위 선택 변경 시 초기화에 함께 쓴다.
# discovery_asset_detail 이 돌려주는 키와 같아야 한다.
_EMPTY_DETAIL: dict[str, Any] = {
    "asset_id": "", "name": "", "asset_type": "", "namespace": "",
    "description": "", "last_modified": "", "url": "",
    "owners": "", "owner_basis_label": "",
    "column_count": 0, "lineage_count": 0, "columns": [],
}

# 2-1 카드(스코프 하위 컨테이너 표)의 검색/페이지 임계치.
_NESTED_SEARCH_MIN = 8
_NESTED_PAGE_SIZE = 12


def _open_tables_action(source: str) -> CallTool:
    """행 클릭 → 3단계 테이블 목록 로드. 평면(2)/계층(2-1) 양쪽 모두 `container` 키를 쓴다."""
    return CallTool(
        "discovery_list_tables",
        arguments={"container": "{{ $event.container }}", "source": source},
        on_success=[
            SetState("tables", RESULT),
            SetState("cur_container", "{{ $event.container }}"),
            SetState("detail", _EMPTY_DETAIL),
        ],
    )


def _scope_rows(
    source: str, containers: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[tuple[str, list[dict[str, Any]]]]]:
    """2단계 행과, 그 하위(2-1 카드) 컨테이너 목록을 만든다.

    반환은 `(rows, children)` — 평면 소스는 `children` 이 빈 리스트다.
    `children` 은 컴포넌트가 아니라 **순수 데이터**(scope, 컨테이너 dicts)다.
    DataTable 은 반드시 PrefabApp 컨텍스트 안에서, 표를 놓을 CardContent 의
    직계 자식으로 만들어야 중복 직렬화가 없다.
    """
    if not _SCOPE_UI.get(source, _SCOPE_DEFAULT)["grouped"]:
        rows = [
            {"container": c["container"], "asset_count": c["asset_count"]}
            for c in containers
        ]
        return rows, []

    buckets: dict[str, list[dict[str, Any]]] = {}
    for c in containers:
        buckets.setdefault(c["project_or_account"], []).append(c)

    rows = []
    children: list[tuple[str, list[dict[str, Any]]]] = []
    # 큰 스코프부터 — 프로젝트명을 코드에 박지 않으려고 데이터 기준으로 정렬한다.
    for scope, items in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        rows.append({
            "scope": scope,
            "children": len(items),
            "assets": sum(i["asset_count"] for i in items),
        })
        children.append((
            scope,
            [
                {"container": i["container"], "asset_count": i["asset_count"]}
                for i in items
            ],
        ))
    return rows, children


# ---- 데이터 도구 (CallTool 대상, 순수 list 반환) ----

@mcp.tool
def discovery_list_containers(source: str) -> list[dict[str, Any]]:
    """소스의 컨테이너 목록을 반환 — MySQL DB / BQ Dataset / Looker 데이터소스 /
    Kafka 서비스 / GCS 버킷 / ES 클러스터.

    Args:
        source: "mysql"(=db) / "bigquery"(=bq) / "looker" / "kafka"(=topic) / "gcs" / "es".
    """
    data = overview_tool()
    s = _resolve_source(source, data["data_sources"])
    return s["containers"] if s else []


@mcp.tool
def discovery_list_tables(container: str, source: str = "", limit: int = 100) -> list[dict[str, Any]]:
    """컨테이너 하위 테이블 목록을 반환 (날짜 샤딩 개별 테이블 제외, 샤딩 그룹만).

    Args:
        container: MySQL DB 명, BigQuery "project.dataset"(혹은 데이터셋명),
            Kafka 서비스, GCS 버킷, ES 클러스터.
        source: 소스 키(mysql/bigquery/looker/kafka/gcs/es). 동명 컨테이너 혼재 방지용.
        limit: 최대 반환 수 (1..500, 기본 100).
    """
    data = list_container(container=container, source=source, limit=limit)
    out: list[dict[str, Any]] = []
    for t in data["tables"]:
        is_group = t.get("asset_type") == "bq_sharded_group"
        out.append({
            "asset_id": t.get("asset_id") or "",
            "name": t.get("name") or "-",
            "type": _TYPE_LABEL.get(t.get("asset_type") or "", t.get("asset_type") or "-"),
            "last_modified": (t.get("last_modified_at") or "")[:10] or "-",
            "is_group": is_group,
        })
    return out


@mcp.tool
def discovery_asset_detail(asset_id: str) -> dict[str, Any]:
    """자산 상세(메타 + 컬럼)를 반환. 테이블 클릭 시 인라인 상세 렌더용.

    Args:
        asset_id: 카탈로그 asset_id (BQ=`project.dataset.table`, MySQL=`mysql:db.table`,
            Kafka=`kafka:{cluster}.{topic}`, GCS=`gcs:{bucket}/{prefix}/`, ES=`es:{cluster}.{index}`).
    """
    d = get_asset(asset_id, history_limit=20, lineage_limit=10)
    a = d.get("asset") or {}
    owners = a.get("owners") or []
    return {
        "asset_id": asset_id,
        "name": a.get("name") or asset_id,
        "asset_type": a.get("asset_type") or "-",
        "namespace": a.get("namespace") or "-",
        "description": a.get("description") or "(설명 없음)",
        "last_modified": (a.get("last_modified_at") or "")[:19] or "-",
        "url": a.get("url") or "",
        "owners": ", ".join(owners) if owners else "-",
        "owner_basis_label": (
            owner_basis_label(a.get("owner_basis"), a.get("owner_source")) if owners else ""
        ),
        "column_count": len(d.get("columns") or []),
        "lineage_count": len(d.get("lineage_recent") or []),
        "columns": [
            {
                "name": c.get("column_name") or "-",
                "type": c.get("data_type") or "-",
                "nullable": c.get("is_nullable") or "-",
                "description": c.get("description") or "",
            }
            for c in (d.get("columns") or [])
        ],
    }


# ---- 인터랙티브 드릴다운 앱 ----

@mcp.tool(app=True)
def discovery_overview() -> PrefabApp:
    """조회 가능한 데이터 자산을 클릭으로 탐색한다 (인터랙티브 드릴다운).

    1단계는 두 축으로 나뉜다 — 📦 데이터 소스(MySQL/BigQuery/Looker/Kafka/GCS/ES)와
    🔄 데이터 파이프라인(적재=Embulk / 변환=예약쿼리).
      · 데이터 소스: 소스 클릭 → 스코프 목록 → 스코프 클릭 → 테이블 목록 → 상세.
        2단계 스코프는 소스의 어휘를 따른다 — BigQuery 는 "프로젝트 선택"이고
        프로젝트 행을 클릭하면 그 프로젝트의 데이터셋 목록이 열린다(project →
        dataset 2계층). MySQL 은 "데이터 베이스 선택"으로 평면 목록이다.
        2단계는 렌더 시점에 미리 그려두고 소스 클릭은 상태만 바꾼다(서버 왕복 없음).
        날짜 샤딩 개별 테이블은 제외되고 샤딩 그룹만 표시된다.
      · 데이터 파이프라인: 적재/변환 클릭 → 해당 잡 목록. 잡 클릭 시 채팅으로
        상세(적재 쿼리/주기 또는 예약쿼리 정리 판정)를 이어서 안내한다.
    """
    data = overview_tool()

    # 2단계 행은 렌더 시점에 미리 만든다 — overview_tool() 이 이미 소스별 컨테이너를
    # 전부 계산해 오므로 소스 클릭에 서버 왕복이 필요 없다. (Rx 로는 값 비교 필터·
    # group-by 가 불가능해서 클라이언트에서 파생시킬 수도 없다.)
    scope_data = {
        s["source"]: _scope_rows(s["source"], s["containers"])
        for s in data["data_sources"]
    }
    scope_rows = {k: v[0] for k, v in scope_data.items()}
    scope_children = {k: v[1] for k, v in scope_data.items()}

    tables = Rx("tables")
    cur_source = Rx("cur_source")
    cur_scope = Rx("cur_scope")
    cur_container = Rx("cur_container")
    detail = Rx("detail")
    ingestion_jobs = Rx("ingestion_jobs")
    sq_result = Rx("sq_result")
    cur_pipeline = Rx("cur_pipeline")

    # 소스 클릭 시 파이프라인 패널을 닫는다(혼동 방지) — 공통 reset.
    _clear_pipeline = [
        SetState("ingestion_jobs", []),
        SetState("sq_result", {"scheduled_queries": []}),
        SetState("cur_pipeline", ""),
    ]
    # 파이프라인 클릭 시 소스 드릴다운 패널을 닫는다.
    _clear_source = [
        SetState("tables", []),
        SetState("cur_source", ""),
        SetState("cur_scope", ""),
        SetState("cur_container", ""),
        SetState("detail", _EMPTY_DETAIL),
    ]

    with PrefabApp(
        title="Discovery 자산 탐색",
        state={
            "tables": [], "cur_source": "", "cur_scope": "", "cur_container": "",
            "detail": _EMPTY_DETAIL,
            "ingestion_jobs": [],
            "sq_result": {"scheduled_queries": []},
            "cur_pipeline": "",
        },
    ) as app:
        # 1단계: 무엇을 탐색할지 — 📦 데이터 소스 / 🔄 데이터 파이프라인
        with Card(css_class="mb-4"):
            with CardHeader():
                CardTitle("1. 무엇을 탐색할까요?")
                Muted("📦 데이터 소스(원본 테이블) 또는 🔄 데이터 파이프라인(적재·변환 잡)을 클릭하세요.")
            with CardContent():
                with Column(gap=3):
                    Muted("📦 데이터 소스")
                    # Row 는 기본 nowrap 이라 칩이 카드 폭을 넘으면 잘린다(Looker 칩 잘림).
                    # 소스/파이프라인 개수는 수집 범위에 따라 늘어나므로 wrap 을 명시한다.
                    with Row(gap=2, css_class="flex-wrap"):
                        for s in data["data_sources"]:
                            disabled = s["container_count"] == 0
                            # 스코프가 있는 소스(BigQuery)는 칩에서 프로젝트 수까지 보여
                            # "프로젝트가 여러 개"라는 사실 자체를 먼저 알린다.
                            _ui = _SCOPE_UI.get(s["source"], _SCOPE_DEFAULT)
                            _scope_kind = _ui.get("scope_kind")
                            _scope_part = (
                                f"{len(scope_rows[s['source']]):,} {_scope_kind} · "
                                if _scope_kind and scope_rows[s["source"]]
                                else ""
                            )
                            label = (
                                f"{s['label']} ({_scope_part}{s['container_count']:,} "
                                f"{s['container_kind']} · {s['total_assets']:,})"
                            )
                            Button(
                                label,
                                variant="outline",
                                disabled=disabled,
                                onClick=[
                                    SetState("cur_source", s["label"]),
                                    SetState("tables", []),
                                    SetState("cur_scope", ""),
                                    SetState("cur_container", ""),
                                    SetState("detail", _EMPTY_DETAIL),
                                    *_clear_pipeline,
                                ],
                            )
                    Muted("🔄 데이터 파이프라인")
                    with Row(gap=2, css_class="flex-wrap"):
                        for p in data["data_pipelines"]:
                            cnt = p.get("job_count")
                            cnt_str = f"{cnt:,}" if isinstance(cnt, int) else "?"
                            label = f"{p['label']} ({cnt_str})"
                            if p["pipeline"] == "ingestion":
                                on_click = [
                                    CallTool(
                                        "discovery_ingestion_jobs",
                                        arguments={},
                                        on_success=[
                                            SetState("ingestion_jobs", RESULT),
                                            SetState("sq_result", {"scheduled_queries": []}),
                                            SetState("cur_pipeline", p["label"]),
                                        ],
                                    ),
                                    *_clear_source,
                                ]
                            else:  # transform — 예약쿼리
                                on_click = [
                                    CallTool(
                                        "discovery_scheduled_queries",
                                        arguments={},
                                        on_success=[
                                            SetState("sq_result", RESULT),
                                            SetState("ingestion_jobs", []),
                                            SetState("cur_pipeline", p["label"]),
                                        ],
                                    ),
                                    *_clear_source,
                                ]
                            Button(label, variant="outline", onClick=on_click)

        # 2단계: 스코프 선택 — 소스별로 한 벌씩 미리 그리고 cur_source 로 하나만 띄운다.
        # BigQuery 는 "프로젝트 선택"(클릭하면 2-1 데이터셋 카드), MySQL 은 "데이터 베이스 선택".
        for s in data["data_sources"]:
            rows = scope_rows[s["source"]]
            if not rows:
                continue
            ui = _SCOPE_UI.get(s["source"], _SCOPE_DEFAULT)
            noun, child_noun = ui["noun"], ui["child_noun"]
            with If(cur_source == s["label"]):
                with Card(css_class="mb-4"):
                    with CardHeader():
                        CardTitle(f"2. {noun} 선택 — {s['label']}")
                        if ui["grouped"]:
                            Muted(
                                f"{noun} {len(rows)}개 · {s['container_count']:,} "
                                f"{child_noun} · 행을 클릭하면 해당 {noun}의 "
                                f"{child_noun} 목록이 열립니다."
                            )
                        else:
                            Muted(
                                f"{noun} {len(rows)}개 · 클릭하면 테이블 목록을 불러옵니다."
                            )
                    with CardContent():
                        if ui["grouped"]:
                            DataTable(
                                columns=[
                                    DataTableColumn(key="scope", header=noun, sortable=True),
                                    DataTableColumn(
                                        key="children",
                                        header=child_noun,
                                        sortable=True,
                                        align="right",
                                    ),
                                    DataTableColumn(
                                        key="assets", header="자산", sortable=True, align="right"
                                    ),
                                ],
                                rows=rows,
                                onRowClick=[
                                    SetState("cur_scope", "{{ $event.scope }}"),
                                    SetState("tables", []),
                                    SetState("cur_container", ""),
                                    SetState("detail", _EMPTY_DETAIL),
                                ],
                            )
                        else:
                            DataTable(
                                columns=[
                                    DataTableColumn(key="container", header=noun, sortable=True),
                                    DataTableColumn(
                                        key="asset_count",
                                        header="자산 수",
                                        sortable=True,
                                        align="right",
                                    ),
                                ],
                                rows=rows,
                                search=True,
                                paginated=True,
                                pageSize=20,
                                onRowClick=_open_tables_action(s["source"]),
                            )

        # 2-1단계: 계층 소스(BigQuery)의 하위 컨테이너 — 스코프 클릭 후 표시.
        # 스코프마다 한 벌씩 미리 그리고 cur_scope 로 하나만 띄운다(서버 왕복 없음).
        for s in data["data_sources"]:
            children = scope_children[s["source"]]
            if not children:
                continue
            ui = _SCOPE_UI.get(s["source"], _SCOPE_DEFAULT)
            noun, child_noun = ui["noun"], ui["child_noun"]
            for scope, items in children:
                with If(cur_scope == scope):
                    with Card(css_class="mb-4"):
                        with CardHeader():
                            CardTitle(f"2-1. {child_noun} 선택 — {scope}")
                            Muted(
                                f"{noun} {scope} 의 {child_noun} {len(items)}개 · "
                                "클릭하면 테이블 목록을 불러옵니다."
                            )
                        with CardContent():
                            DataTable(
                                columns=[
                                    DataTableColumn(
                                        key="container", header=child_noun, sortable=True
                                    ),
                                    DataTableColumn(
                                        key="asset_count",
                                        header="자산 수",
                                        sortable=True,
                                        align="right",
                                    ),
                                ],
                                rows=items,
                                search=len(items) > _NESTED_SEARCH_MIN,
                                paginated=len(items) > _NESTED_PAGE_SIZE,
                                pageSize=_NESTED_PAGE_SIZE,
                                onRowClick=_open_tables_action(s["source"]),
                            )

        # 3단계: 테이블 목록 (컨테이너 클릭 후 표시)
        with If(tables.length() > 0):
            with Card(css_class="mb-4"):
                with CardHeader():
                    CardTitle(f"3. 테이블 — {cur_container}")
                    Muted(f"{tables.length()} 건 · 날짜 샤딩은 샤딩 그룹(prefix_*)으로만 표시")
                with CardContent():
                    DataTable(
                        columns=[
                            DataTableColumn(key="name", header="이름", sortable=True),
                            DataTableColumn(key="type", header="타입", sortable=True),
                            DataTableColumn(key="last_modified", header="최근 수정", sortable=True),
                        ],
                        rows=tables,
                        search=True,
                        paginated=True,
                        pageSize=20,
                        onRowClick=[
                            CallTool(
                                "discovery_asset_detail",
                                arguments={"asset_id": "{{ $event.asset_id }}"},
                                on_success=SetState("detail", RESULT),
                            ),
                            SendMessage(
                                "방금 `{{ $event.asset_id }}` 자산을 선택했어요. "
                                "이 자산에 대해 추가로 볼 수 있는 정보를 안내해 주세요."
                            ),
                        ],
                    )

        # 4단계: 자산 상세 (테이블 클릭 후 표시). 컬럼이 없는 자산도 owner 는 보이도록
        # 카드는 자산 선택 여부로, 컬럼 표만 컬럼 유무로 띄운다.
        with If(detail["asset_id"] != ""):
            with Card(css_class="mb-4"):
                with CardHeader():
                    CardTitle(f"📋 {detail['name']}")
                    Muted(f"{detail['asset_type']} · {detail['namespace']} · "
                          f"최근수정 {detail['last_modified']} · "
                          f"컬럼 {detail['column_count']} · lineage {detail['lineage_count']}")
                    Muted(f"Owners: {detail['owners']}")
                    with If(detail["owner_basis_label"] != ""):
                        Muted(f"기준: {detail['owner_basis_label']}")
                with CardContent():
                    with Column(gap=3):
                        Muted(detail["description"])
                        with If(detail["columns"].length() > 0):
                            DataTable(
                                columns=[
                                    DataTableColumn(key="name", header="컬럼", sortable=True),
                                    DataTableColumn(key="type", header="타입", sortable=True),
                                    DataTableColumn(key="nullable", header="Null"),
                                    DataTableColumn(key="description", header="설명"),
                                ],
                                rows=detail["columns"],
                                search=True,
                                paginated=True,
                                pageSize=10,
                            )

        # 파이프라인 P1: 적재(Embulk) 잡 목록 (적재 클릭 후 표시)
        with If(ingestion_jobs.length() > 0):
            with Card(css_class="mb-4"):
                with CardHeader():
                    CardTitle(f"🔄 {cur_pipeline}")
                    Muted(f"{ingestion_jobs.length()} 개 적재 잡 · 행을 클릭하면 적재 쿼리/주기/최근 적재 시각을 안내합니다.")
                with CardContent():
                    DataTable(
                        columns=[
                            DataTableColumn(key="source", header="소스(MySQL)", sortable=True),
                            DataTableColumn(key="target", header="대상(BigQuery)", sortable=True),
                            DataTableColumn(key="schedule_kind", header="주기", sortable=True),
                            DataTableColumn(key="mode", header="방식"),
                        ],
                        rows=ingestion_jobs,
                        search=True,
                        paginated=True,
                        pageSize=20,
                        onRowClick=SendMessage(
                            "방금 적재 잡 `{{ $event.target }}` (소스 `{{ $event.source }}`)을 선택했어요. "
                            "discovery_ingestion_info 로 이 테이블의 적재 쿼리·주기·최근 적재 시각을 안내해 주세요."
                        ),
                    )

        # 파이프라인 P2: 변환(예약쿼리) 목록 (변환 클릭 후 표시)
        with If(sq_result["scheduled_queries"].length() > 0):
            with Card(css_class="mb-4"):
                with CardHeader():
                    CardTitle(f"🔄 {cur_pipeline}")
                    Muted(f"{sq_result['scheduled_queries'].length()} 개 예약쿼리 · "
                          "verdict=orphan 은 결과물이 안 쓰이는 정리 대상. 행 클릭 시 콘솔 URL·소비자 상세를 안내합니다.")
                with CardContent():
                    DataTable(
                        columns=[
                            DataTableColumn(key="display_name", header="예약쿼리", sortable=True),
                            DataTableColumn(key="verdict", header="판정", sortable=True),
                            DataTableColumn(key="run_count", header="실행수", sortable=True, align="right"),
                            DataTableColumn(key="non_sq_readers", header="소비자수", sortable=True, align="right"),
                            DataTableColumn(key="schedule_hint", header="주기"),
                        ],
                        rows=sq_result["scheduled_queries"],
                        search=True,
                        paginated=True,
                        pageSize=20,
                        onRowClick=SendMessage(
                            "방금 예약쿼리 `{{ $event.destination }}` (판정: {{ $event.verdict }})을 선택했어요. "
                            "discovery_scheduled_query_detail 로 콘솔 URL·소스·소비자 상세를 안내해 주세요."
                        ),
                    )
    return app
