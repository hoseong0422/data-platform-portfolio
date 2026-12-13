"""discovery.lineage — BFS 그래프 (노드 200 / 엣지 1000 상한).

group_shards=True (기본) 일 때 일자별 샤딩 테이블 (`{prefix}_YYYYMMDD`) 을
그룹 자산 (`{prefix}_*`) 으로 정규화해서 노드 폭발을 막는다.

정규화 우선순위 (src/dst 둘 다):
  1) catalog_assets.metadata.shard_group_id 가 있으면 그 값
  2) 없으면 asset_id 가 `_YYYYMMDD$` 매치되면 `_*` 로 변환 (ghost shard 폴백)

since_days 로 최근 mutation 만 가져온다 (기본 90일). catalog_lineage 가
365일 보관이라 옛날 shard 의 lineage 가 노이즈가 되는 걸 막기 위함.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Literal, Optional

from google.cloud import bigquery

from .client import catalog_table, get_client

MAX_NODES = 200
MAX_EDGES = 1000

_SHARD_RE = re.compile(r"_\d{8}(_\d{4})?$")

Direction = Literal["up", "down", "both"]


def _shard_norm_expr(col: str) -> str:
    """asset_id 컬럼을 shard `_YYYYMMDD(_HHMM)?$` 패턴이면 `_*` 로 정규화."""
    return (
        f"IF(REGEXP_CONTAINS({col}, r'_\\d{{8}}(_\\d{{4}})?$'), "
        f"REGEXP_REPLACE({col}, r'_\\d{{8}}(_\\d{{4}})?$', '_*'), {col})"
    )


def _norm_sql(group_shards: bool) -> tuple[str, str]:
    """BFS / fallback 공통: e.src_asset_id, e.dst_asset_id 정규화 expression.

    group_shards=True 면 catalog_assets.metadata.shard_group_id 우선,
    없으면 정규식 폴백. catalog_assets 는 alias `s` (src), `d` (dst) 사용.
    """
    if group_shards:
        return (
            f"COALESCE(JSON_VALUE(s.metadata, '$.shard_group_id'), {_shard_norm_expr('e.src_asset_id')})",
            f"COALESCE(JSON_VALUE(d.metadata, '$.shard_group_id'), {_shard_norm_expr('e.dst_asset_id')})",
        )
    return "e.src_asset_id", "e.dst_asset_id"


def _normalize_pattern(asset_id: str) -> str:
    return _SHARD_RE.sub("_*", asset_id)


def _resolve_root(asset_id: str, client: bigquery.Client) -> str:
    """root 정규화 — catalog_assets metadata 우선, 없으면 정규식 폴백."""
    sql = f"""
    SELECT JSON_VALUE(metadata, '$.shard_group_id') AS group_id
    FROM {catalog_table('catalog_assets')}
    WHERE asset_id = @asset_id
    LIMIT 1
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("asset_id", "STRING", asset_id)]
    )
    rows = list(client.query(sql, job_config=job_config).result())
    if rows and rows[0]["group_id"]:
        return rows[0]["group_id"]
    return _normalize_pattern(asset_id)


def find_siblings(asset_id: str, client: Optional[bigquery.Client] = None) -> list[str]:
    """동일 leaf name (마지막 `.` 이후) 을 가진 다른 자산을 catalog_assets 에서 찾는다.

    그룹 자산 (`_*`) 도 마지막 segment 가 동일하면 후보로 잡힌다. 자기 자신은 제외.
    프로젝트(`project_id.dataset.leaf`)는 무시하고 `dataset.leaf` 가 다르면 후보.
    """
    if client is None:
        client = get_client()
    if "." not in asset_id:
        return []
    leaf = asset_id.rsplit(".", 1)[-1]
    if not leaf:
        return []
    sql = f"""
    SELECT asset_id
    FROM {catalog_table('catalog_assets')}
    WHERE ENDS_WITH(asset_id, CONCAT('.', @leaf))
      AND asset_id != @self
    ORDER BY asset_id
    LIMIT 20
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("leaf", "STRING", leaf),
            bigquery.ScalarQueryParameter("self", "STRING", asset_id),
        ]
    )
    return [r["asset_id"] for r in client.query(sql, job_config=job_config).result()]


def lineage(
    asset_id: str,
    direction: Direction = "both",
    depth: int = 2,
    columns: bool = False,
    confidence_min: float = 0.7,
    group_shards: bool = True,
    since_days: int = 90,
    client: Optional[bigquery.Client] = None,
) -> dict[str, Any]:
    """asset_id 를 시작으로 BFS 로 lineage 그래프를 만든다.

    direction="both" 여도 root 의 조상(ancestors) + 자손(descendants) 만 탐색한다.
    상류 노드에서 다시 하류로 꺾는 확장 (= root 와 무관한 형제 테이블) 은 하지 않는다.

    Args:
        asset_id: 출발 노드.
        direction: up=상류, down=하류, both=양방향.
        depth: 최대 hop (1..5).
        columns: True 면 catalog_lineage_columns 사용.
        confidence_min: columns=True 일 때만 적용.
        group_shards: True 면 일자별 shard 테이블을 그룹 자산으로 정규화.
        since_days: 최근 N 일 이내 observed_at 인 mutation 만 사용 (기본 90).
            0 이면 시간 필터 미적용 (전체 retention 사용).
    """
    if client is None:
        client = get_client()
    depth = max(1, min(int(depth), 5))
    since_days = max(0, int(since_days))

    root = _resolve_root(asset_id, client) if group_shards else asset_id

    table = "catalog_lineage_columns" if columns else "catalog_lineage"
    conf_filter = " AND confidence >= @conf_min" if columns else ""
    time_filter = (
        " AND observed_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)"
        if (since_days > 0 and not columns) else ""
    )
    # catalog_lineage_columns 는 observed_at 컬럼 있는지 모름. 일단 columns=True 면 시간필터 생략.

    nodes: dict[str, int] = {root: 0}
    node_side: dict[str, str] = {root: "root"}
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple] = set()
    # 방향별 frontier 분리 — 상류 노드는 상류로만, 하류 노드는 하류로만 확장.
    # (both 일 때 상류 노드의 다른 하류 = root 와 무관한 노드가 끌려오는 것 방지)
    up_frontier: set[str] = {root} if direction in ("up", "both") else set()
    down_frontier: set[str] = {root} if direction in ("down", "both") else set()
    truncated = False
    depth_reached = 0

    for hop in range(1, depth + 1):
        if (not up_frontier and not down_frontier) or truncated:
            break

        if group_shards:
            # frontier 매치 조건 (direction 별, OR-based, correlated 없음):
            #   1) e.src_asset_id IN @ids                                       — direct
            #   2) JSON_VALUE(s.metadata,'$.shard_group_id') IN @ids             — catalog_assets 매핑
            #   3) REGEXP shard 매치 후 prefix_* 가 @ids                          — ghost shard 폴백
            # src/dst 정규화도 동일 우선순위.
            shard_norm_src = (
                "IF(REGEXP_CONTAINS(e.src_asset_id, r'_\\d{8}(_\\d{4})?$'), "
                "REGEXP_REPLACE(e.src_asset_id, r'_\\d{8}(_\\d{4})?$', '_*'), e.src_asset_id)"
            )
            shard_norm_dst = (
                "IF(REGEXP_CONTAINS(e.dst_asset_id, r'_\\d{8}(_\\d{4})?$'), "
                "REGEXP_REPLACE(e.dst_asset_id, r'_\\d{8}(_\\d{4})?$', '_*'), e.dst_asset_id)"
            )
            # down 확장: 하류 frontier 를 src 로 하는 엣지 / up 확장: 상류 frontier 를 dst 로.
            src_match = (
                "(e.src_asset_id IN UNNEST(@dn_ids) "
                f"OR JSON_VALUE(s.metadata, '$.shard_group_id') IN UNNEST(@dn_ids) "
                f"OR {shard_norm_src} IN UNNEST(@dn_ids))"
            )
            dst_match = (
                "(e.dst_asset_id IN UNNEST(@up_ids) "
                f"OR JSON_VALUE(d.metadata, '$.shard_group_id') IN UNNEST(@up_ids) "
                f"OR {shard_norm_dst} IN UNNEST(@up_ids))"
            )
            match_clauses = []
            if down_frontier:
                match_clauses.append(src_match)
            if up_frontier:
                match_clauses.append(dst_match)
            where_match = f"({' OR '.join(match_clauses)})"

            src_norm = (
                f"COALESCE(JSON_VALUE(s.metadata, '$.shard_group_id'), {shard_norm_src})"
            )
            dst_norm = (
                f"COALESCE(JSON_VALUE(d.metadata, '$.shard_group_id'), {shard_norm_dst})"
            )
            edge_cols = (
                "'column' AS relation, e.src_column, e.dst_column, e.confidence"
                if columns else
                "ANY_VALUE(e.relation) AS relation, NULL AS src_column, NULL AS dst_column, NULL AS confidence"
            )
            group_clause = (
                "" if columns
                else f"GROUP BY src_asset_id, dst_asset_id"
            )

            sql = f"""
            SELECT
              {src_norm} AS src_asset_id,
              {dst_norm} AS dst_asset_id,
              {edge_cols}
            FROM {catalog_table(table)} e
            LEFT JOIN {catalog_table('catalog_assets')} s ON s.asset_id = e.src_asset_id
            LEFT JOIN {catalog_table('catalog_assets')} d ON d.asset_id = e.dst_asset_id
            WHERE {where_match}{conf_filter}{time_filter}
            {group_clause}
            LIMIT @lim
            """
        else:
            edge_select = (
                "src_asset_id, dst_asset_id, 'column' AS relation, "
                "src_column, dst_column, confidence"
                if columns else
                "src_asset_id, dst_asset_id, relation, "
                "NULL AS src_column, NULL AS dst_column, NULL AS confidence"
            )
            clauses = []
            if down_frontier:
                clauses.append("src_asset_id IN UNNEST(@dn_ids)")
            if up_frontier:
                clauses.append("dst_asset_id IN UNNEST(@up_ids)")
            where_clause = " OR ".join(clauses)
            sql = f"""
            SELECT DISTINCT {edge_select}
            FROM {catalog_table(table)}
            WHERE ({where_clause}){conf_filter}{time_filter}
            LIMIT @lim
            """

        params = [
            bigquery.ScalarQueryParameter("lim", "INT64", MAX_EDGES * 2),
        ]
        if up_frontier:
            params.append(bigquery.ArrayQueryParameter("up_ids", "STRING", list(up_frontier)))
        if down_frontier:
            params.append(bigquery.ArrayQueryParameter("dn_ids", "STRING", list(down_frontier)))
        if columns:
            params.append(
                bigquery.ScalarQueryParameter("conf_min", "FLOAT64", float(confidence_min))
            )
        if since_days > 0 and not columns:
            params.append(bigquery.ScalarQueryParameter("days", "INT64", since_days))
        job_config = bigquery.QueryJobConfig(query_parameters=params)
        rows = list(client.query(sql, job_config=job_config).result())

        next_up: set[str] = set()
        next_down: set[str] = set()
        for r in rows:
            src, dst = r["src_asset_id"], r["dst_asset_id"]
            # catalog_lineage_columns 의 src_asset_id NULL (sqlglot 추적 실패 79%)
            # 은 실제 노드가 아니다 — skip 하고 fallback 단계에 맡긴다.
            if src is None or dst is None:
                continue
            if src == dst:
                continue
            # 이 엣지가 어느 방향 확장으로 잡혔는지 분류.
            # up 엣지: 상류 frontier 로 들어오는 엣지 (src 가 새 조상 후보)
            # down 엣지: 하류 frontier 에서 나가는 엣지 (dst 가 새 자손 후보)
            is_up_edge = dst in up_frontier
            is_down_edge = src in down_frontier
            if not is_up_edge and not is_down_edge:
                continue
            key = (src, dst, r["relation"], r.get("src_column"), r.get("dst_column"))
            if key in seen_edges:
                continue
            if len(edges) >= MAX_EDGES:
                truncated = True
                break
            # 엣지의 새 끝점을 노드로 넣을 수 있을 때만 엣지를 넣는다. 노드 상한에 걸린 뒤에도
            # 엣지만 들어가면 끝점이 nodes 에 없는 엣지가 생겨 레이아웃이 KeyError 로 죽는다
            # (BQ 스크립트 임시 테이블 `_script*` 이 수백 개 붙은 자산에서 실제 발생).
            new_nodes: list[tuple[str, str, set[str]]] = []
            if is_up_edge and src not in nodes:
                new_nodes.append((src, "up", next_up))
            if is_down_edge and dst not in nodes:
                new_nodes.append((dst, "down", next_down))
            if len(nodes) + len(new_nodes) > MAX_NODES:
                truncated = True
                continue
            seen_edges.add(key)
            edge: dict[str, Any] = {
                "src": src,
                "dst": dst,
                "relation": r["relation"],
            }
            if columns:
                edge["src_column"] = r.get("src_column")
                edge["dst_column"] = r.get("dst_column")
                edge["confidence"] = r.get("confidence")
            edges.append(edge)

            for nid, side, frontier in new_nodes:
                nodes[nid] = hop
                node_side[nid] = side
                frontier.add(nid)

        depth_reached = hop
        if truncated:
            break
        up_frontier = next_up
        down_frontier = next_down

    source_columns: dict[str, list[str]] = {}
    if columns:
        # catalog_lineage_columns 에 매핑이 없는 자산은 catalog_lineage(자산 단위)
        # 로 보강해서 source/target 자산을 노드로 추가하고, catalog_columns 에서
        # 그 자산들의 컬럼 리스트를 동봉한다 (UI 가 "(매핑 미추적)" + 컬럼 리스트로 렌더).
        truncated = _apply_asset_fallback(
            nodes_dict=nodes,
            node_side=node_side,
            edges=edges,
            seen_edges=seen_edges,
            direction=direction,
            depth=depth,
            since_days=since_days,
            group_shards=group_shards,
            client=client,
            truncated=truncated,
        )
        source_columns = _fetch_source_columns(edges, client)

    return {
        "root": root,
        "nodes": [
            {"id": n, "depth": d, "side": node_side.get(n, "root")}
            for n, d in nodes.items()
        ],
        "edges": edges,
        "truncated": truncated,
        "depth_reached": depth_reached,
        "source_columns": source_columns,
    }


def _apply_asset_fallback(
    *,
    nodes_dict: dict[str, int],
    node_side: dict[str, str],
    edges: list[dict[str, Any]],
    seen_edges: set[tuple],
    direction: Direction,
    depth: int,
    since_days: int,
    group_shards: bool,
    client: bigquery.Client,
    truncated: bool,
) -> bool:
    """컬럼 lineage 결과에 빠진 방향을 catalog_lineage(자산 단위)로 한 hop 보강.

    fallback edge 는 `fallback=True`, src_column/dst_column/confidence=NULL.
    node_side 기준으로 상류 노드는 상류 보강만, 하류 노드는 하류 보강만 받는다
    (root 와 무관한 형제 테이블 유입 방지).
    """
    in_count: dict[str, int] = defaultdict(int)
    out_count: dict[str, int] = defaultdict(int)
    for e in edges:
        out_count[e["src"]] += 1
        in_count[e["dst"]] += 1

    targets_up: set[str] = set()  # 이 자산을 dst 로 하는 source 가 필요
    targets_down: set[str] = set()  # 이 자산을 src 로 하는 target 이 필요
    for node, node_depth in nodes_dict.items():
        if node_depth >= depth:
            continue
        side = node_side.get(node, "root")
        if direction in ("up", "both") and side in ("root", "up") and in_count[node] == 0:
            targets_up.add(node)
        if direction in ("down", "both") and side in ("root", "down") and out_count[node] == 0:
            targets_down.add(node)

    if not targets_up and not targets_down:
        return truncated

    src_norm, dst_norm = _norm_sql(group_shards)
    clauses: list[str] = []
    params: list[Any] = []
    if targets_up:
        clauses.append(f"{dst_norm} IN UNNEST(@up_ids)")
        params.append(bigquery.ArrayQueryParameter("up_ids", "STRING", list(targets_up)))
    if targets_down:
        clauses.append(f"{src_norm} IN UNNEST(@down_ids)")
        params.append(bigquery.ArrayQueryParameter("down_ids", "STRING", list(targets_down)))
    where_clause = " OR ".join(clauses)

    time_filter = ""
    if since_days > 0:
        time_filter = (
            " AND e.observed_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)"
        )
        params.append(bigquery.ScalarQueryParameter("days", "INT64", since_days))
    params.append(bigquery.ScalarQueryParameter("lim", "INT64", MAX_EDGES * 2))

    sql = f"""
    SELECT
      {src_norm} AS src_asset_id,
      {dst_norm} AS dst_asset_id,
      ANY_VALUE(e.relation) AS relation
    FROM {catalog_table('catalog_lineage')} e
    LEFT JOIN {catalog_table('catalog_assets')} s ON s.asset_id = e.src_asset_id
    LEFT JOIN {catalog_table('catalog_assets')} d ON d.asset_id = e.dst_asset_id
    WHERE ({where_clause}){time_filter}
    GROUP BY src_asset_id, dst_asset_id
    LIMIT @lim
    """
    job_config = bigquery.QueryJobConfig(query_parameters=params)
    rows = list(client.query(sql, job_config=job_config).result())

    for r in rows:
        src, dst = r["src_asset_id"], r["dst_asset_id"]
        if src == dst:
            continue
        if dst in targets_up and src not in nodes_dict:
            new_node, anchor, new_side = src, dst, "up"
        elif src in targets_down and dst not in nodes_dict:
            new_node, anchor, new_side = dst, src, "down"
        elif src in nodes_dict and dst in nodes_dict:
            # 이미 그래프에 있는 자산끼리. 컬럼 매핑 없는 pair 만 fallback 으로 보강.
            new_node, anchor, new_side = None, None, None
        else:
            continue

        edge_key = (src, dst, "fallback", None, None)
        if edge_key in seen_edges:
            continue
        if len(edges) >= MAX_EDGES:
            truncated = True
            break
        if new_node is not None:
            new_depth = nodes_dict[anchor] + 1
            if new_depth > depth:
                continue
            if len(nodes_dict) >= MAX_NODES:
                truncated = True
                continue
            nodes_dict[new_node] = new_depth
            node_side[new_node] = new_side

        seen_edges.add(edge_key)
        edges.append({
            "src": src,
            "dst": dst,
            "relation": r["relation"] or "bq_query",
            "src_column": None,
            "dst_column": None,
            "confidence": None,
            "fallback": True,
        })

    return truncated


def _fetch_source_columns(
    edges: list[dict[str, Any]],
    client: bigquery.Client,
) -> dict[str, list[str]]:
    """fallback edge 에 등장하는 자산의 컬럼 리스트를 catalog_columns 에서 fetch.

    그룹 자산 (`_*`) 은 catalog_columns 에 직접 row 가 없을 수 있어 빈 리스트.
    """
    asset_ids: set[str] = set()
    for e in edges:
        if e.get("fallback"):
            asset_ids.add(e["src"])
            asset_ids.add(e["dst"])
    if not asset_ids:
        return {}

    sql = f"""
    SELECT asset_id,
           ARRAY_AGG(column_name ORDER BY ordinal_position) AS cols
    FROM {catalog_table('catalog_columns')}
    WHERE asset_id IN UNNEST(@ids)
    GROUP BY asset_id
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ArrayQueryParameter("ids", "STRING", list(asset_ids))
        ]
    )
    rows = client.query(sql, job_config=job_config).result()
    return {r["asset_id"]: list(r["cols"]) for r in rows}


def to_mermaid(graph: dict[str, Any]) -> str:
    """lineage 결과를 Mermaid graph LR 문법으로 변환. 라벨은 풀 asset_id 그대로.

    column lineage (edge 에 src_column/dst_column 키 존재) 일 때 edge 라벨은
    `src_col → dst_col` 형태. 그 외 (테이블 단위) 는 relation (`bq_query` 등).
    """
    nodes = graph["nodes"]
    edges = graph["edges"]
    node_ids = {n["id"]: f"n{i}" for i, n in enumerate(nodes)}
    is_column_mode = any("src_column" in e or "dst_column" in e for e in edges)
    lines = ["graph LR"]
    for n in nodes:
        label = n["id"].replace('"', '\\"')
        lines.append(f'  {node_ids[n["id"]]}["{label}"]')
    for e in edges:
        src_id = node_ids.get(e["src"])
        dst_id = node_ids.get(e["dst"])
        if not src_id or not dst_id:
            continue
        if is_column_mode:
            sc = e.get("src_column") or "?"
            dc = e.get("dst_column") or "?"
            label = f"{sc} → {dc}"
        else:
            label = e["relation"]
        # Mermaid edge 라벨에 `|` 가 들어가면 끝나므로 escape.
        label = str(label).replace("|", "/").replace('"', '\\"')
        lines.append(f"  {src_id} -->|\"{label}\"| {dst_id}")
    return "\n".join(lines)
