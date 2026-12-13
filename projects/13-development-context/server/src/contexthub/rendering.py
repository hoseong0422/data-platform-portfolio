"""맥락 markdown 조립. 메타 줄은 에이전트가 아니라 서버가 결정적으로 채운다 (pr-analysis §3)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

_KST = timezone(timedelta(hours=9))

SECTION_TITLES = {
    "summary": "요약",          # 맨 위 3줄 (0.9.0). 사람이 이것만 읽고 더 읽을지 정한다
    "why": "왜",
    "decisions": "결정 / 바꾼 것",
    "reverts_or_alternatives": "되돌림·택하지 않은 안",
    "outside_code": "코드 밖에서 한 일",
    "operations": "운영 주의",
    "verification": "검증",
    "follow_up": "후속",
}


def pr_url(b: dict[str, Any]) -> str:
    return f"https://{b['host']}/{b['full_name']}/pull/{b['number']}"


def kst(iso: str | None) -> str:
    """GitHub 시각(UTC ISO)을 KST `YYYY-MM-DD HH:MM` 으로. 팀이 읽는 시각은 모두 KST 다 (D-55)."""
    if not iso:
        return "-"
    try:
        return datetime.fromisoformat(iso).astimezone(_KST).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso[:16]


def meta_head(b: dict[str, Any]) -> str:
    """맥락 머리 메타 줄. 생성 시각은 0.15.0 전에 수집해 아직 채우지 않은 PR 이면 뺀다 (D-55)."""
    opened = f" · 생성 {kst(b['opened_at'])}" if b.get("opened_at") else ""
    return f"PR #{b['number']}{opened} · 머지 {kst(b.get('merged_at'))} · 작성 {b['author_login']}"


def meta_lines(b: dict[str, Any]) -> list[str]:
    lines = [meta_head(b)]
    keys = []
    for w in b["work_items"]:
        if w["source"] == "branch":
            keys.append(f"{w['key']} (브랜치명 기준)")
            continue
        sib = [s for s in b["siblings"] if s["key"] == w["key"]]
        nums = [s["number"] for s in sib]
        if b["number"] in nums and len(nums) > 1:
            i = nums.index(b["number"])
            pos = f"{len(nums)}건 중 {i + 1}번째"
            near = [f"이전 #{nums[i - 1]}" if i > 0 else "", f"다음 #{nums[i + 1]}" if i + 1 < len(nums) else ""]
            pos += ", " + " · ".join(x for x in near if x)
            keys.append(f"{w['key']} ({pos})")
        else:
            keys.append(w["key"])
    if keys:
        lines.append("작업 " + ", ".join(keys))
    if b["assets"]:
        lines.append("자산: " + " · ".join(f"{a['asset_type']} {a['asset_key']}" for a in b["assets"]))
    if b["reverts"]:
        lines.append("되돌린 PR: " + ", ".join(f"#{r['number']}" for r in b["reverts"]))
    return lines


def commentable_lines(markdown: str) -> set[int]:
    """코멘트를 받을 줄 — 섹션 본문만. 제목·PR 메타·섹션 이름·근거 줄은 서버가 정하는 틀이라 고칠 대상이 아니다."""
    out: set[int] = set()
    in_section = False
    for i, line in enumerate(markdown.split("\n")):
        s = line.strip()
        if s.startswith("## "):
            in_section = True
            continue
        if in_section and s and not s.startswith("#") and not s.startswith("근거:"):
            out.add(i)
    return out


def render_context(b: dict[str, Any], sections: dict[str, str], refs: list[str]) -> str:
    out = [f"# {b['title']}", *meta_lines(b), ""]
    for key, title in SECTION_TITLES.items():
        text = (sections.get(key) or "").strip()
        if text:
            out += [f"## {title}", text, ""]
    if refs:
        out.append("근거: " + " · ".join(refs))
    return "\n".join(out).strip() + "\n"


_SUMMARY_HEAD = f"## {SECTION_TITLES['summary']}"


def summary_of(markdown: str) -> str:
    """본문의 요약 섹션 내용. 없으면 빈 문자열 (0.9.0 이전 맥락)."""
    lines = markdown.split("\n")
    if _SUMMARY_HEAD not in (line.strip() for line in lines):
        return ""
    i = [line.strip() for line in lines].index(_SUMMARY_HEAD) + 1
    out = []
    while i < len(lines) and not lines[i].startswith("## ") and not lines[i].startswith("근거:"):
        out.append(lines[i])
        i += 1
    return "\n".join(out).strip()


def insert_summary(markdown: str, summary: str) -> str:
    """요약이 없는 기존 맥락의 첫 섹션 앞에 요약 섹션을 넣는다. 나머지 줄은 그대로 둔다."""
    if summary_of(markdown) or not summary.strip():
        return markdown
    lines = markdown.split("\n")
    at = next((i for i, line in enumerate(lines) if line.startswith("## ")), len(lines))
    return "\n".join([*lines[:at], _SUMMARY_HEAD, summary.strip(), "", *lines[at:]])


def _refresh_head(markdown: str, b: dict[str, Any]) -> str:
    """저장된 본문의 머리 메타 줄을 지금 값으로 바꾼다.

    메타 줄은 초안을 쓸 때 본문에 박힌다(render_context). 0.15.0 전 맥락은 `PR #N · 머지 YYYY-MM-DD · 작성 X`
    (날짜만, 생성 시각 없음)이고, 생성 시각은 백필로 나중에 채워진다. 본문을 다시 쓰지 않고 조회할 때 서버가 정하는
    줄만 갈아 끼운다. 맥락 버전(context_revisions)을 늘리지 않고 기존 맥락 전부에 같은 형식을 준다 (D-55).
    첫 섹션 앞에서 `PR #<이 PR 번호> · ` 로 시작하는 줄만 바꾸고, 작성자가 고쳐 형식이 다르면 그대로 둔다."""
    lines = markdown.split("\n")
    prefix = f"PR #{b['number']} · "
    for i, line in enumerate(lines):
        if line.startswith("## "):
            break
        if line.startswith(prefix):
            lines[i] = meta_head(b)
            break
    return "\n".join(lines)


def pr_line_head(r: dict[str, Any], label: str = "") -> str:
    """context_search 와 context_recent 가 함께 쓰는 PR 줄 머리 (D-55, D-56).

    `- [subject 360] example-org/platform#776 (생성 2026-11-24 10:11, 머지 2026-11-25 15:02) [근거 필요]`
    `owner/name#번호` 는 context_get_pr(repo, number) 에 그대로 넣는 값이라 레포 전체 이름을 쓴다(대상 레포가 여럿이다).
    시각은 괄호 안에 둬 제목, 스니펫과 경계가 분명하다. 생성 시각을 아직 채우지 않은 PR 은 `(머지 …)` 만 쓴다.
    Orca 플러그인이 이 머리를 정규식 하나로 읽으므로 두 도구가 따로 만들지 않고 여기서만 만든다."""
    times = (f"생성 {kst(r['opened_at'])}, " if r.get("opened_at") else "") + f"머지 {kst(r.get('merged_at'))}"
    return f"- [subject {r['subject_id']}] {r['full_name']}#{r['number']} ({times}){label}"


def search_line(r: dict[str, Any], label: str = "") -> str:
    """context_search 의 PR 맥락 한 줄 (0.15.0, D-55). 머리 + `제목 (일치 a/b) — 스니펫`."""
    return (f"{pr_line_head(r, label)} {r['title']}"
            + (f" (일치 {r['matched']}/{r['terms']})" if r["terms"] > 1 else "")
            + f" — {r['snippet']}")


def recent_line(r: dict[str, Any], label: str = "") -> str:
    """context_recent 의 PR 맥락 한 항목 (0.16.0, D-56). `store.list_contexts` 행을 받는다.

    첫 줄은 검색 줄과 같은 머리에 제목으로 끝난다. 스니펫 자리에 맨 위 요약을 두되 같은 줄에 ` — ` 로 붙이지 않고
    다음 줄들에 두 칸 들여 쓴다. 제목에 ` — ` 가 들어 있어도 제목과 요약의 경계가 흔들리지 않게 하기 위해서다.
    요약이 없는 맥락(0.9.0 전에 쓰고 cli summarize 를 거치지 않은 것)은 첫 줄만 쓴다."""
    head = pr_line_head({**r, "full_name": r["repo"]}, label) + f" {r['title']}"
    summary = [f"  {line.strip()}" for line in (r.get("summary") or "").splitlines() if line.strip()]
    return "\n".join([head, *summary])


def render_for_reader(b: dict[str, Any]) -> str:
    """MCP 조회용. 되돌려진 PR 은 경고를 붙인다 — 동료가 폐기된 결정을 사실로 받아들이지 않게."""
    cur = b.get("current")
    warn = ""
    if b["reverted_by"]:
        warn = "⚠️ " + ", ".join(f"#{r['number']}({r['title']})" for r in b["reverted_by"]) + " 에서 되돌려짐\n\n"
    warn += "".join(f"🔄 {pr_ref(b, r)}({r['title']}) 에서 바뀜: {r['what']} (에이전트 판정)\n"
                    for r in b.get("changed_by", []))
    later = [r for r in b.get("later", []) if (r["full_name"], r["number"]) not in _linked(b)]
    if later:
        warn += ("이후 같은 DAG·테이블·작업 키를 바꾼 PR: " + ", ".join(pr_ref(b, r) for r in later)
                 + " — 지금 기준은 최신 맥락에서 확인\n")
    if warn and not warn.endswith("\n\n"):
        warn += "\n"
    if not cur:
        return warn + "\n".join([f"# {b['title']}", *meta_lines(b), "", "(승인된 맥락 없음)", pr_url(b)])
    from .store import state_of

    state = state_of(cur)
    label = ""
    if state == "needs_why":
        label = f"\n(근거 필요 — 변경 이유가 PR 자료에 없다. 확인할 것: {cur['question'] or '변경 이유'})\n"
    elif state == "trivial":
        label = f"\n(사소한 변경으로 판단: {cur['question'] or '-'})\n"
    return warn + _refresh_head(cur["markdown"], b) + label + f"\n출처: {provenance(b)}\n{pr_url(b)}"


def pr_ref(b: dict[str, Any], r: dict[str, Any]) -> str:
    """같은 레포면 #번호, 다른 레포면 레포이름#번호 — 작업 키는 레포를 넘나든다."""
    return f"#{r['number']}" if r.get("full_name", b["full_name"]) == b["full_name"] else \
        f"{r['full_name'].split('/')[-1]}#{r['number']}"


def _linked(b: dict[str, Any]) -> set[tuple[str, int]]:
    return {(r.get("full_name", b["full_name"]), r["number"]) for r in [*b.get("changed_by", []), *b["reverted_by"]]}


def later_notice(b: dict[str, Any]) -> list[dict[str, Any]]:
    """UI 용 — 바뀜·되돌림으로 이미 보인 PR 은 빼고 '이후 같은 자산 변경' 만."""
    return [r for r in b.get("later", []) if (r["full_name"], r["number"]) not in _linked(b)]


def provenance(b: dict[str, Any]) -> str:
    """누가 썼나 — 상태가 아니라 출처로 보인다 (D-34)."""
    cur = b["current"]
    if cur.get("source") == "author":
        return f"작성자가 직접 편집 ({cur.get('edited_by') or '-'}, {(cur.get('created_at') or '')[:10]})"
    if b.get("has_author_input"):
        return "작성자 입력·리뷰 코멘트를 반영해 에이전트가 작성"
    return "에이전트가 PR 자료로 작성"


# ---------------------------------------------------------------- 채택된 Slack 논의 (D-48)
SLACK_KIND = {"decision": "결정", "caution": "운영 주의", "open_question": "논의 중"}
SLACK_STATUS = {"decided": "확정", "proposed": "제안 — 확정 아님", "reversed": "번복됨", "open": "결론 없음"}


def slack_label(t: dict[str, Any]) -> str:
    return f"{SLACK_KIND.get(t['kind'], t['kind'])}·{SLACK_STATUS.get(t['status'], t['status'])}"


def slack_line(t: dict[str, Any]) -> str:
    """검색·자산 이력·Jira 키 응답에 덧붙이는 한 줄. `[slack N]` 을 context_slack_thread 에 그대로 넘기면 된다."""
    first = next((s.strip("- ").strip() for s in (t.get("summary") or "").split("\n") if s.strip()), "")
    return (f"- [slack {t['id']}] [Slack {slack_label(t)} · #{t['channel_name']} · {t['started_at'][:10]}] {t['title']}"
            + (f" — {first}" if first else ""))


def slack_section(threads: list[dict[str, Any]]) -> str:
    if not threads:
        return ""
    return ("\n\n---\n\n## 관련 Slack 논의 (사람이 채택) — 전체 내용은 context_slack_thread(\"<번호>\")\n"
            + "\n".join(slack_line(t) for t in threads))


def render_slack_for_reader(t: dict[str, Any]) -> str:
    """MCP 조회용 Slack 스레드 전체. PR 맥락이 아니라 대화 요약이라는 것과 확정 여부를 먼저 보인다."""
    from .slack_collect import message_link

    warn = ""
    if t["status"] in ("proposed", "open", "reversed"):
        warn = f"⚠️ {SLACK_STATUS[t['status']]} — 이 스레드만으로 지금 기준이라고 보지 말 것\n\n"
    out = [warn + f"# [Slack 논의] {t['title']}",
           f"slack {t['id']} · {slack_label(t)} · #{t['channel_name']} · 시작 {t['started_at'][:10]} · 메시지 {t['message_count']}"]
    if t["assets"] or t["jira_keys"] or t["pr_urls"]:
        out.append("관련: " + " · ".join([*t["jira_keys"], *t["assets"], *t["pr_urls"]]))
    if t.get("summary"):
        out += ["", "## 요약", t["summary"]]
    out += ["", "## 전체 내용"]
    for p in t["points"]:
        link = message_link(t["permalink"], t["channel_id"], t["thread_ts"], p["ts"][0]) if p["ts"] else ""
        out.append(f"- {p['text']}" + (f" (근거 {link})" if link else ""))
    ok = [lk for lk in t.get("linked", []) if lk["ok"]]
    if ok:
        out += ["", "스레드에 걸린 메시지도 요약에 포함: " + ", ".join(lk["url"] for lk in ok)]
    out += ["", f"출처: Slack 공개 채널 스레드를 에이전트가 요약 · 수집 대상자가 채택({(t.get('reviewed_at') or '')[:10]})",
            t["permalink"]]
    return "\n".join(out)
