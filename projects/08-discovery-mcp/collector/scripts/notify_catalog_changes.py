"""discovery 카탈로그 변경 Slack 알림.

DAG 1회 실행 기준으로 (1) 전일 대비 신규 자산(테이블)과 (2) 당일 컬럼 변경 이력을
모아 1건의 요약 메시지를 Slack 으로 전송한다. Z016(MySQL)/Z017(BQ) 양쪽에서 호출.

신규 테이블 = catalog_assets.first_seen_at 가 오늘(KST)인 자산
  (BQ: bq_creation_time, MySQL: create_time 기반이므로 "어제 없다가 오늘 생성"을 포착).
컬럼 변경 = catalog_columns_history.observed_at 가 오늘(KST)인 행
  (BQ 는 columns_diff_history, MySQL 은 mysql_columns_diff_history 가 채움).

변경이 하나도 없으면(notify_when_empty=False) 전송하지 않는다 — 매일 무의미한 알림 방지.
"""
from __future__ import annotations

import logging
from typing import Any

from google.cloud import bigquery

log = logging.getLogger("discovery.notify")

# source 별 자산 범위 필터.
#   new_assets: catalog_assets.asset_type 화이트리스트
#   columns   : catalog_columns_history.asset_id 범위 (SQL boolean 식)
_SCOPE = {
    "bq": {
        "asset_types": (
            "bq_table", "bq_view", "bq_materialized_view",
            "bq_external", "bq_sharded_group",
        ),
        "column_scope": "NOT STARTS_WITH(asset_id, 'mysql:') "
                        "AND NOT STARTS_WITH(asset_id, 'looker')",
        "label": "BigQuery",
    },
    "mysql": {
        "asset_types": ("mysql_table",),
        "column_scope": "STARTS_WITH(asset_id, 'mysql:')",
        "label": "MySQL",
    },
}

# 메시지에 펼쳐 보일 최대 항목 수 (초과분은 "...외 N건"으로 축약).
_MAX_LIST = 20
# Block Kit: 신규 테이블을 데이터셋(namespace)별로 묶어 보여줄 때의 상한.
_MAX_GROUPS = 15          # 펼쳐 보일 최대 데이터셋 수
_MAX_PER_GROUP = 15       # 데이터셋당 펼쳐 보일 최대 테이블 수
_SECTION_LIMIT = 2800     # Slack section mrkdwn 3000자 제한에 대한 안전 여유
# 컬럼 변경의 before/after 값 최대 길이. STRUCT 타입 전체 문자열은 2,000자를 넘기도 해
# 한 줄만으로 section 3000자 제한을 넘겨 Slack 이 400 invalid_attachments 로 거부한다.
_MAX_VALUE_LEN = 200
# attachment 좌측 컬러 바.
_SLACK_COLOR = "#2EB67D"


def _fetch_new_assets(client: bigquery.Client, scope: dict) -> list[dict[str, Any]]:
    types_sql = ", ".join(f"'{t}'" for t in scope["asset_types"])
    # 샤딩 테이블 노이즈 제거: 이미 샤딩 그룹(bq_sharded_group)에 속한 bq_table 샤드는
    # 신규로 보고하지 않는다 (asset_groups.sql 이 metadata.$.shard_group_id 를 patch).
    #   - 매일 추가되는 일자별 샤드(_YYYYMMDD)는 그룹이 흡수하므로 제외.
    #   - 완전히 새로운 prefix 의 첫 샤드는 그날 bq_sharded_group 자산이 신규 생성되어
    #     화이트리스트로 보고되므로 누락되지 않음.
    sql = f"""
    SELECT
      asset_id, asset_type, namespace, name, display_name, url,
      JSON_VALUE(metadata, '$.latest_shard_id') AS latest_shard_id
    FROM `analytics-project.data_catalog.catalog_assets`
    WHERE DATE(first_seen_at, 'Asia/Seoul') = CURRENT_DATE('Asia/Seoul')
      AND asset_type IN ({types_sql})
      AND NOT (
        asset_type = 'bq_table'
        AND JSON_VALUE(metadata, '$.shard_group_id') IS NOT NULL
      )
    ORDER BY namespace, asset_id
    """
    return [dict(r) for r in client.query(sql).result()]


def _fetch_column_changes(client: bigquery.Client, scope: dict) -> list[dict[str, Any]]:
    # 샤딩 테이블 노이즈 제거: 샤드(bq_table, metadata.$.shard_group_id 보유)의 변경은
    # 그룹 asset_id(`{project}.{dataset}.{prefix}_*`)로 치환한 뒤 동일 변경을 1건으로 합친다.
    # 예: 같은 컬럼 추가가 31개 샤드에 잡히면 31줄이 아니라 "(샤드 31개)" 1줄.
    sql = f"""
    WITH h AS (
      SELECT asset_id AS shard_id, column_name, change_type, before_value, after_value
      FROM `analytics-project.data_catalog.catalog_columns_history`
      WHERE DATE(observed_at, 'Asia/Seoul') = CURRENT_DATE('Asia/Seoul')
        AND ({scope["column_scope"]})
    ),
    shard_groups AS (
      SELECT asset_id, JSON_VALUE(metadata, '$.shard_group_id') AS group_id
      FROM `analytics-project.data_catalog.catalog_assets`
      WHERE asset_type = 'bq_table'
        AND JSON_VALUE(metadata, '$.shard_group_id') IS NOT NULL
    )
    SELECT
      COALESCE(g.group_id, h.shard_id) AS asset_id,
      h.column_name, h.change_type, h.before_value, h.after_value,
      COUNT(DISTINCT h.shard_id) AS shard_count
    FROM h
    LEFT JOIN shard_groups g ON g.asset_id = h.shard_id
    GROUP BY 1, 2, 3, 4, 5
    ORDER BY 1, 2, 3
    """
    return [dict(r) for r in client.query(sql).result()]


def _clip(v: Any, limit: int = _MAX_VALUE_LEN) -> Any:
    """긴 값(STRUCT 타입 전체 등)을 limit 자로 자르고 잘린 길이를 표기."""
    if v is None:
        return None
    s = str(v)
    return s if len(s) <= limit else f"{s[:limit]}…(+{len(s) - limit}자)"


def _fmt_change(c: dict[str, Any]) -> str:
    ct = c["change_type"]
    col = f"`{c['asset_id']}`.{c['column_name']}"
    before = _clip(c.get("before_value"))
    after = _clip(c.get("after_value"))
    n = int(c.get("shard_count") or 1)
    suffix = f"  _(샤드 {n}개)_" if n > 1 else ""
    if ct == "column_added":
        return f"  • [추가] {col} ({after or '?'}){suffix}"
    if ct == "column_removed":
        return f"  • [삭제] {col} ({before or '?'}){suffix}"
    if ct == "type_changed":
        return f"  • [타입] {col}: {before} → {after}{suffix}"
    if ct == "nullable_changed":
        return f"  • [NULL] {col}: {before} → {after}{suffix}"
    if ct == "description_changed":
        return f"  • [설명] {col} 변경{suffix}"
    return f"  • [{ct}] {col}{suffix}"


def _short_name(a: dict[str, Any]) -> str:
    """테이블 짧은 이름 — display_name → name → asset_id 마지막 segment."""
    return a.get("display_name") or a.get("name") or a["asset_id"].rsplit(".", 1)[-1]


def _console_url(a: dict[str, Any]) -> str | None:
    """BQ 콘솔 deeplink. catalog 의 url 우선, 없으면(샤딩 그룹) 최신 샤드로 링크."""
    if a.get("url"):
        return a["url"]
    # bq_sharded_group 은 url 이 NULL → latest_shard_id(실제 테이블)로 deeplink.
    target = a.get("latest_shard_id") or a.get("asset_id") or ""
    parts = target.split(".")
    if len(parts) >= 3:
        p, ds, tbl = parts[0], parts[1], ".".join(parts[2:])
        return (
            f"https://console.cloud.google.com/bigquery?project={p}"
            f"&ws=!1m5!1m4!4m3!1s{p}!2s{ds}!3s{tbl}"
        )
    return None


def _name_md(a: dict[str, Any]) -> str:
    """Slack mrkdwn 표기 — 링크가 있으면 <url|name>, 없으면 `name`."""
    name = _short_name(a)
    url = _console_url(a)
    return f"<{url}|{name}>" if url else f"`{name}`"


def _chunk_lines(lines: list[str], limit: int = _SECTION_LIMIT) -> list[str]:
    """줄 목록을 section mrkdwn 글자 수 제한에 맞춰 여러 덩어리로 분할."""
    chunks: list[str] = []
    buf: list[str] = []
    size = 0
    for ln in lines:
        # 한 줄이 limit 을 넘으면 덩어리를 나눠도 소용없으므로 줄 자체를 자른다.
        if len(ln) > limit:
            ln = ln[: limit - 1] + "…"
        if buf and size + len(ln) + 1 > limit:
            chunks.append("\n".join(buf))
            buf, size = [], 0
        buf.append(ln)
        size += len(ln) + 1
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def _summary_text(*, label: str, new_assets: list, col_changes: list) -> str:
    """blocks 미지원 클라이언트/알림 미리보기용 fallback 텍스트."""
    return (
        f"[Discovery] {label} 카탈로그 변경 — "
        f"신규 테이블 {len(new_assets)} · 컬럼 변경 {len(col_changes)}"
    )


def _build_blocks(
    *, dag_id: str, run_id: str, label: str,
    new_assets: list[dict], col_changes: list[dict],
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f"🔍 [Discovery] {label} 카탈로그 변경", "emoji": True},
        },
        {
            "type": "context",
            "elements": [{
                "type": "mrkdwn",
                "text": f"DAG `{dag_id}`  ·  신규 테이블 *{len(new_assets)}*  ·  컬럼 변경 *{len(col_changes)}*",
            }],
        },
        {"type": "divider"},
    ]

    # ── 신규 테이블 (데이터셋별 그룹핑) ──────────────────────────────────────
    if new_assets:
        groups: dict[str, list[dict]] = {}
        for a in new_assets:
            groups.setdefault(a.get("namespace") or "(기타)", []).append(a)

        blocks.append({"type": "section", "text": {
            "type": "mrkdwn", "text": f"*🆕 신규 테이블* ({len(new_assets)})"}})

        for i, ns in enumerate(sorted(groups)):
            if i >= _MAX_GROUPS:
                blocks.append({"type": "context", "elements": [{
                    "type": "mrkdwn", "text": f"…외 {len(groups) - _MAX_GROUPS}개 데이터셋"}]})
                break
            items = groups[ns]
            names = [f"• {_name_md(a)}" for a in items[:_MAX_PER_GROUP]]
            line = "\n".join(names)
            if len(items) > _MAX_PER_GROUP:
                line += f"\n…외 {len(items) - _MAX_PER_GROUP}건"
            blocks.append({"type": "section", "text": {
                "type": "mrkdwn", "text": f"*{ns}* ({len(items)})\n{line}"[:_SECTION_LIMIT]}})
    else:
        blocks.append({"type": "section", "text": {
            "type": "mrkdwn", "text": "*🆕 신규 테이블* — 없음"}})

    blocks.append({"type": "divider"})

    # ── 컬럼 변경 ───────────────────────────────────────────────────────────
    if col_changes:
        blocks.append({"type": "section", "text": {
            "type": "mrkdwn", "text": f"*✏️ 컬럼 변경* ({len(col_changes)})"}})
        lines = [_fmt_change(c) for c in col_changes[:_MAX_LIST]]
        if len(col_changes) > _MAX_LIST:
            lines.append(f"…외 {len(col_changes) - _MAX_LIST}건")
        for chunk in _chunk_lines(lines):
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": chunk}})
    else:
        blocks.append({"type": "section", "text": {
            "type": "mrkdwn", "text": "*✏️ 컬럼 변경* — 없음"}})

    return blocks


def notify_catalog_changes(
    *,
    project: str,
    location: str,
    source: str,
    dag_id: str,
    run_id: str,
    slack_conn_id: str,
    channel: str,
    notify_when_empty: bool = False,
) -> dict[str, int]:
    """오늘자 신규 자산 + 컬럼 변경을 모아 Slack 요약 1건 전송.

    Args:
        source: 'bq' | 'mysql' — 자산 범위.
        notify_when_empty: 변경이 없을 때도 전송할지 (기본 False).

    Returns:
        {"new_assets": N, "col_changes": M, "sent": 0|1}
    """
    if source not in _SCOPE:
        raise ValueError(f"unknown source: {source} (bq|mysql)")
    scope = _SCOPE[source]

    client = bigquery.Client(project=project, location=location)
    new_assets = _fetch_new_assets(client, scope)
    col_changes = _fetch_column_changes(client, scope)

    log.info(
        "discovery 변경 감지 — source=%s new_assets=%d col_changes=%d",
        source, len(new_assets), len(col_changes),
    )

    if not new_assets and not col_changes and not notify_when_empty:
        log.info("변경 없음 — Slack 전송 생략")
        return {"new_assets": 0, "col_changes": 0, "sent": 0}

    blocks = _build_blocks(
        dag_id=dag_id, run_id=run_id, label=scope["label"],
        new_assets=new_assets, col_changes=col_changes,
    )
    summary = _summary_text(
        label=scope["label"], new_assets=new_assets, col_changes=col_changes,
    )

    # Airflow worker 에서만 import (provider 의존).
    from airflow.providers.slack.hooks.slack_webhook import SlackWebhookHook

    hook = SlackWebhookHook(slack_webhook_conn_id=slack_conn_id)
    # text 는 알림 미리보기/blocks 미지원 fallback, blocks 는 attachment 안에 넣어 컬러 바 부여.
    hook.send(
        text=summary,
        channel=channel,
        attachments=[{"color": _SLACK_COLOR, "blocks": blocks}],
    )
    log.info("Slack 전송 완료 — channel=%s", channel)
    return {"new_assets": len(new_assets), "col_changes": len(col_changes), "sent": 1}
