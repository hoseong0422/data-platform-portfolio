"""뷰 DDL → 테이블 단위 lineage 파서 (relation='bq_view_ref').

왜 필요한가
-----------
`transform/lineage.sql` 은 audit job 의 `CREATE_VIEW` 이벤트로만 뷰 lineage 를 만든다.
뷰는 한 번 만들면 재생성되지 않으므로 수집창(전일 1일치)에 거의 잡히지 않는다 —
실측 결과 prod-project 뷰 264개 중 inbound edge 를 가진 건 10개(3.8%)뿐이었다.

analytics-project 는 비개발자 접근용 프로젝트로 설계돼 prod-project 데이터를 **authorized view
로만** 노출한다(`orgops_*` 데이터셋 전체가 뷰). 즉 뷰 lineage 가 없으면 두 프로젝트가
카탈로그 그래프상 완전히 분리된 섬으로 남는다. 그래서 audit 이벤트가 아니라
**현재 뷰 정의(DDL)의 정적 파싱**으로 매일 엣지를 재생성한다.

입력은 `catalog_assets.metadata.bq_ddl` (assets staging 이 INFORMATION_SCHEMA.TABLES.ddl
을 그대로 담아둔 값)이라 별도 INFORMATION_SCHEMA 스캔이 필요 없다.

파싱상 함정 3가지 (실측으로 확인)
---------------------------------
1. DDL 은 `CREATE VIEW x AS SELECT ... FROM y` 전문이라 CREATE 대상(x, 뷰 자신)도
   `exp.Table` 로 잡힌다 → 자기 참조 엣지가 생기므로 제외해야 한다.
2. 일부 뷰가 참조를 **프로젝트 번호**로 기록한다
   (`510431973101.service-adb.p_ads_...`). 그대로 두면 asset_id 가 매칭되지 않아
   dangling 엣지가 된다 → 번호를 프로젝트 id 로 정규화한다.
3. `dataset.table` 2-part 참조는 뷰가 속한 프로젝트가 default project 다 — 뷰마다 다르다.
   (sqlglot_lineage 는 같은 문제를 job 실행 프로젝트 기준으로 푼다)

와일드카드 참조(`prod-project.service-b.app_applog_*`)는 그대로 둔다 —
`transform/asset_groups.sql` 이 만드는 샤딩 그룹 asset_id
(`{project}.{dataset}.{prefix}_*`) 와 표기가 정확히 일치하므로 바로 매칭된다.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)

RELATION = "bq_view_ref"

# 프로젝트 번호 → 프로젝트 id. BQ 는 두 표기를 모두 허용하지만 카탈로그 asset_id 는
# 항상 프로젝트 id 기준이라 정규화가 필요하다.
# 새 프로젝트를 SOURCE_PROJECTS 에 추가할 때 여기에도 번호를 등록할 것.
PROJECT_NUMBER_TO_ID: dict[str, str] = {
    "510431973101": "prod-project",
    "573862337653": "analytics-project",
    "971851610453": "org-gifty",
    "220308106593": "service-a-moves",
    "234668824569": "service-b",
    "126774484451": "market-c-project",
}

_BACKTICK_STRIP = "`\"[]"

# 부분 연도 와일드카드(`reward_log_2024*`, `event_completes_2025*`)를 샤딩 그룹 표기(`prefix_*`)
# 로 정규화한다. asset_groups.sql 은 `_YYYYMMDD` 전체를 떼어낸 `prefix_*` 만 그룹 자산으로
# 만들기 때문에, 연도 일부만 쓴 참조는 그대로 두면 dangling 이 된다.
# `app_applog_*` 처럼 이미 숫자가 없는 경우는 매치되지 않아 그대로 유지된다.
_PARTIAL_SHARD_WILDCARD = re.compile(r"_\d{1,8}\*$")


@dataclass
class ViewLineageRow:
    src_asset_id: str
    dst_asset_id: str
    relation: str = RELATION


@dataclass
class ViewParseStats:
    views_total: int = 0
    views_no_ddl: int = 0
    views_parse_fail: int = 0
    views_no_refs: int = 0
    views_ok: int = 0
    edges_emitted: int = 0
    refs_project_number_normalized: int = 0
    refs_qualified_by_default: int = 0
    refs_shard_wildcard_normalized: int = 0
    parse_fail_samples: list[str] = field(default_factory=list)


def stats_summary(s: ViewParseStats) -> str:
    return (
        f"views={s.views_total} ok={s.views_ok} no_ddl={s.views_no_ddl} "
        f"parse_fail={s.views_parse_fail} no_refs={s.views_no_refs} "
        f"edges={s.edges_emitted} "
        f"proj_num_normalized={s.refs_project_number_normalized} "
        f"default_qualified={s.refs_qualified_by_default} "
        f"shard_wildcard_normalized={s.refs_shard_wildcard_normalized}"
    )


def _clean(part: str | None) -> str:
    return (part or "").strip(_BACKTICK_STRIP)


def _project_of(asset_id: str) -> str:
    return asset_id.split(".", 1)[0]


def _create_target(parsed: exp.Expression) -> str | None:
    """`CREATE VIEW <target> AS ...` 의 target asset_id (없으면 None)."""
    if not isinstance(parsed, exp.Create):
        return None
    this = parsed.this
    # exp.Create.this 는 보통 exp.Table 또는 컬럼목록을 가진 exp.Schema.
    if isinstance(this, exp.Schema):
        this = this.this
    if not isinstance(this, exp.Table):
        return None
    catalog, db, name = _clean(this.catalog), _clean(this.db), _clean(this.name)
    if catalog and db and name:
        return f"{catalog}.{db}.{name}"
    return None


def extract_refs(
    ddl: str,
    *,
    default_project: str,
    stats: ViewParseStats | None = None,
) -> set[str]:
    """뷰 DDL 에서 참조하는 fully-qualified asset_id 집합을 뽑는다.

    CREATE 대상(뷰 자신)과 CTE 이름은 제외된다. CTE 는 1-part 로 파싱되고
    (catalog, db, name) 3요소를 모두 요구하므로 자연히 걸러진다.
    """
    parsed = sqlglot.parse_one(ddl, dialect="bigquery")
    target = _create_target(parsed)

    refs: set[str] = set()
    for tbl in parsed.find_all(exp.Table):
        catalog, db, name = _clean(tbl.catalog), _clean(tbl.db), _clean(tbl.name)
        if not name:
            continue
        if db and not catalog:
            # 2-part 참조 → 뷰가 속한 프로젝트가 default project
            catalog = default_project
            if stats:
                stats.refs_qualified_by_default += 1
        if not (catalog and db):
            continue  # CTE / 미해석 참조
        if catalog in PROJECT_NUMBER_TO_ID:
            catalog = PROJECT_NUMBER_TO_ID[catalog]
            if stats:
                stats.refs_project_number_normalized += 1
        normalized = _PARTIAL_SHARD_WILDCARD.sub("_*", name)
        if normalized != name:
            name = normalized
            if stats:
                stats.refs_shard_wildcard_normalized += 1
        refs.add(f"{catalog}.{db}.{name}")

    if target:
        refs.discard(target)
    return refs


def build_rows(views: list[dict]) -> tuple[list[ViewLineageRow], ViewParseStats]:
    """뷰 목록 → lineage 엣지.

    views: [{"asset_id": "proj.ds.view", "ddl": "CREATE VIEW ... AS SELECT ..."}]
    반환 엣지는 (src, dst) 중복 제거된 상태.
    """
    stats = ViewParseStats()
    seen: set[tuple[str, str]] = set()
    rows: list[ViewLineageRow] = []

    for v in views:
        stats.views_total += 1
        asset_id = v.get("asset_id") or ""
        ddl = v.get("ddl") or ""
        if not asset_id or not ddl.strip():
            stats.views_no_ddl += 1
            continue

        try:
            refs = extract_refs(
                ddl, default_project=_project_of(asset_id), stats=stats
            )
        except Exception as e:  # sqlglot ParseError 등
            stats.views_parse_fail += 1
            if len(stats.parse_fail_samples) < 5:
                stats.parse_fail_samples.append(f"{asset_id}: {type(e).__name__}: {e}")
            continue

        refs.discard(asset_id)  # 자기 참조 방어 (target 추출 실패 대비)
        if not refs:
            stats.views_no_refs += 1
            continue

        stats.views_ok += 1
        for src in sorted(refs):
            key = (src, asset_id)
            if key in seen:
                continue
            seen.add(key)
            rows.append(ViewLineageRow(src_asset_id=src, dst_asset_id=asset_id))

    stats.edges_emitted = len(rows)
    if stats.parse_fail_samples:
        logger.warning("View DDL parse failures (sample): %s", stats.parse_fail_samples)
    return rows, stats
