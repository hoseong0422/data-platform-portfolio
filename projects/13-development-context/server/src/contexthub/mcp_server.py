"""조회 전용 MCP (stateless, 2026-07-28 스펙 — D-04).

맥락을 쓰는 tool 은 없다. 쓰기는 머지 → 에이전트 → 작성자 DM 승인 경로 하나뿐이다 (trigger-hitl.md §7).
승인된 맥락만 보여준다.
"""

from __future__ import annotations

import time

from mcp.server import MCPServer

from . import store, usage
from .rendering import recent_line, render_for_reader, render_slack_for_reader, search_line, slack_line, slack_section

INSTRUCTIONS = """\
ContextHub 는 팀의 머지된 PR 맥락(왜 바꿨나, 결정·번복 이유, 코드 밖에서 한 일, 운영 주의)을 보관한다.
모든 머지 PR 의 맥락이 자동으로 공개된다. 각 맥락 끝의 "출처:" 가 에이전트가 PR 자료로 썼는지, 작성자가
보강·편집했는지를 알려준다. "근거 필요" 는 변경 이유가 PR 자료에 없어 추측하지 않은 것이고, "사소한 변경" 은
남길 맥락이 거의 없는 것이다. "⚠️ … 에서 되돌려짐" 은 이미 폐기된 결정이다. "🔄 … 에서 바뀜" 은 뒤 PR 이 결정 일부를
바꾼 것(에이전트 판정)이고, "이후 같은 DAG·테이블·작업 키를 바꾼 PR" 이 보이면 지금 기준은 그 최신 맥락에서 확인한다.
맨 위 "요약" 3줄로 더 읽을지 정한다.
context_search 의 각 줄은 `[subject N] owner/name#번호 (생성 …, 머지 …)` 로 시작한다. `owner/name` 과 번호를
context_get_pr(repo, number) 에 그대로 넣으면 전체 맥락이 나온다. 시각은 모두 KST 이고, 생성 시각이 없는 줄도 있다.
context_recent 는 검색어 없이 최근 머지된 PR 맥락을 같은 머리로 보여 주고, 제목 다음 들여 쓴 줄이 맨 위 요약이다.
"[slack N]" 은 PR 이 아니라 Slack 공개 채널 논의를 요약한 것으로, 수집 대상자가 채택한 것만 나온다.
전체 내용은 context_slack_thread("N") (Slack 스레드 링크도 된다). "제안"·"결론 없음" 은 확정된 결정이 아니다.
코드를 바꾸기 전에 그 파일·DAG·테이블의 과거 맥락을 먼저 찾아본다.
"""

_LABEL = {"needs_why": " [근거 필요]", "trivial": " [사소함]"}

mcp = MCPServer(name="contexthub", title="ContextHub", version="0.16.0", instructions=INSTRUCTIONS)


def _render_many(ids: list[int], limit: int) -> str:
    out = [render_for_reader(store.pull_bundle(i)) for i in ids[:limit]]
    return "\n\n---\n\n".join(out) if out else "결과 없음"


@mcp.tool(
    title="Search team context",
    description=(
        "팀의 PR 맥락을 단어 단위로 검색한다. 단어 중 하나라도 맞으면 나오고, 많이 맞은 순으로 정렬된다 "
        "(각 줄의 '일치 n/m'). DAG 코드·테이블명·Jira 키·한국어 키워드 모두 부분일치. 의미 검색은 하지 않으므로 "
        "결과가 없거나 빗나가면 동의어·영문(예: 중복 → dedup, distinct)으로 바꿔 다시 찾는다. "
        "특정 DAG·테이블의 이력은 context_asset_history 가 더 정확하다."
    ),
)
async def context_search(query: str, limit: int = 10) -> str:
    t0 = time.monotonic()
    rows = store.search(query, min(limit, 20))
    slack = store.search_slack(query, 5)
    # 음수 id = Slack 스레드 (usage.py) — 결과 없음 비율에 Slack 적중도 세기 위해 한 줄에 함께 남긴다
    usage.record("mcp", "context_search", query, [r["subject_id"] for r in rows] + [-s["id"] for s in slack], t0)
    if not rows and not slack:
        return "결과 없음 — 다른 단어·영문·식별자로 다시 찾아 보세요"
    out = "\n".join(search_line(r, _LABEL.get(r["state"], "")) for r in rows) or "(PR 맥락 결과 없음)"
    if slack:
        out += "\n\nSlack 논의 (사람이 채택, 전체 내용은 context_slack_thread):\n" + "\n".join(
            slack_line(s) + (f" (일치 {s['matched']}/{s['terms']})" if s["terms"] > 1 else "") for s in slack)
    return out


@mcp.tool(
    title="Recent team context",
    description=(
        "최근 머지된 PR 맥락 목록(머지 시각 최신순, 최대 20). 각 항목 첫 줄은 context_search 줄과 같은 머리에 제목, "
        "다음 들여 쓴 줄들은 맨 위 요약이다. repo(owner/name)로 레포를 좁힌다. 검색어 없이 최근 변화를 훑을 때 쓴다."
    ),
)
async def context_recent(limit: int = 10, repo: str | None = None) -> str:
    t0 = time.monotonic()
    rows = store.list_contexts(repo=repo or None, limit=max(1, min(limit, 20)))
    usage.record("mcp", "context_recent", f"limit={limit}" + (f" repo={repo}" if repo else ""),
                 [r["subject_id"] for r in rows], t0)
    if not rows:
        return f"{repo} 에 공개된 맥락이 없다 (대상 레포가 아니거나 아직 수집 전)." if repo else "결과 없음"
    return "\n".join(recent_line(r, _LABEL.get(r["state"], "")) for r in rows)


@mcp.tool(title="Get PR context", description="PR 하나의 맥락. repo 는 owner/name.")
async def context_get_pr(repo: str, number: int) -> str:
    t0 = time.monotonic()
    sid = store.subject_by_pr(repo, number)
    usage.record("mcp", "context_get_pr", f"{repo}#{number}", [sid] if sid is not None else [], t0)
    if sid is None:
        return f"{repo}#{number} 는 수집되지 않았다 (ContextHub 도입 전 PR 이거나 대상 레포가 아님)."
    return render_for_reader(store.pull_bundle(sid))


@mcp.tool(title="Asset history", description="DAG 코드(예: P001)나 BQ 테이블(project.dataset.table)을 바꾼 PR 맥락을 최신순으로.")
async def context_asset_history(asset: str, limit: int = 5) -> str:
    t0 = time.monotonic()
    ids = store.subjects_by_asset(asset)
    slack = store.slack_by_asset(asset)
    usage.record("mcp", "context_asset_history", asset, ids + [-s["id"] for s in slack], t0)
    if not ids and not slack:
        return "결과 없음"
    return (_render_many(ids, min(limit, 10)) if ids else "(이 자산을 바꾼 PR 맥락 없음)") + slack_section(slack)


@mcp.tool(title="Work item history", description="Jira 키(예: TICKET)로 묶인 PR 맥락을 시간순으로.")
async def context_work_item(key: str, limit: int = 20) -> str:
    t0 = time.monotonic()
    ids = store.subjects_by_work_item(key)
    slack = store.slack_by_work_item(key)
    usage.record("mcp", "context_work_item", key, ids + [-s["id"] for s in slack], t0)
    if not ids and not slack:
        return "결과 없음"
    return (_render_many(ids, min(limit, 30)) if ids else "(이 작업 키로 묶인 PR 맥락 없음)") + slack_section(slack)


@mcp.tool(
    title="Slack thread",
    description=(
        "사람이 채택한 Slack 논의 하나의 전체 내용(요약·근거 링크 달린 내용·관련 자산). thread 는 다른 도구 결과의 "
        "[slack N] 의 N, 또는 Slack 스레드·메시지 링크. 채택되지 않은 스레드는 보이지 않는다."
    ),
)
async def context_slack_thread(thread: str) -> str:
    t0 = time.monotonic()
    t = store.adopted_slack_thread(thread)
    usage.record("mcp", "context_slack_thread", thread, [-t["id"]] if t else [], t0)
    if not t:
        return f"{thread}: 채택된 Slack 논의가 아니다 (없거나, 아직 검토 대기·버림 상태)."
    return render_slack_for_reader(t)
