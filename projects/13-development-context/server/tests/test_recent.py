"""최근 맥락 목록 context_recent (0.16.0, D-56).

Orca 플러그인이 검색 전 기본 화면에 최근 맥락을 보인다. 줄 머리는 검색 줄과 같은 정규식으로 읽혀야 한다.
"""

from __future__ import annotations

import asyncio
import re

from fastapi.testclient import TestClient

from contexthub import mcp_server, store
from contexthub.extract import FileChange
from contexthub.rendering import insert_summary
from test_store import gh_pr
from test_usage import HEADERS, mcp_client  # noqa: F401 (pytest fixture)

REPO_IDS = {"example-org/airflow-dags": 1, "example-org/platform": 2}
OPENED = "2026-11-24T06:45:00Z"      # KST 2026-11-24 15:45

# Orca 플러그인이 검색 줄 머리를 읽는 정규식 (줄 앞 "- " 는 떼고 읽는다)
HEAD = re.compile(r"^\[subject (\d+)\] ([\w.-]+\/[\w.-]+)#(\d+) \((?:생성 (\S+ \S+), )?머지 (\S+ \S+|-)\)"
                  r"(?: \[(근거 필요|사소함)\])? ")


def ingest(number, merged, *, repo="example-org/platform", opened=OPENED, title=None):
    rid = store.ensure_repo("github.com", REPO_IDS[repo], repo)
    pr = gh_pr(number, merged=merged, title=title or f"변경 {number}")
    if opened:
        pr["created_at"] = opened
    return store.upsert_pull(rid, pr, [FileChange("contexthub/x.py", "modified")], [("module", "contexthub")], [], [])


def publish(sid, markdown="## 왜\n- 이유", *, summary=None, action="draft", quality="ok", question=None):
    if summary:
        markdown = insert_summary(markdown, summary)
    return store.add_revision(sid, action=action, markdown=markdown, question=question, quality=quality, refs=[],
                              agent_model="x", inputs_digest="d", publish=True)


def recent(**kw):
    return asyncio.run(mcp_server.context_recent(**kw))


def heads(out):
    return [line for line in out.splitlines() if line.startswith("- ")]


def test_recent_format_with_summary_and_label(database):
    sid = ingest(776, "2026-11-25T06:02:41Z", title="TICKET 검색 — 응답 개선")
    publish(sid, "## 결정\n- 바꿈", summary="- 요약 1\n- 요약 2", action="ask_why", quality="missing", question="왜?")
    assert recent() == (
        f"- [subject {sid}] example-org/platform#776 (생성 2026-11-24 15:45, 머지 2026-11-25 15:02)"
        " [근거 필요] TICKET 검색 — 응답 개선\n"
        "  - 요약 1\n"
        "  - 요약 2"
    )


def test_recent_orders_by_merge_time_newest_first(database):
    a = ingest(1, "2026-11-20T00:00:00Z")
    b = ingest(2, "2026-11-22T00:00:00Z")
    c = ingest(3, "2026-11-21T00:00:00Z", repo="example-org/airflow-dags")
    for s in (b, a, c):                               # 공개 순서가 아니라 머지 시각 순
        publish(s)
    ids = [int(HEAD.match(h[2:]).group(1)) for h in heads(recent())]
    assert ids == [b, c, a]


def test_recent_limit_default_and_cap(database):
    for n in range(1, 26):
        publish(ingest(n, f"2026-11-{n:02d}T00:00:00Z"))
    assert len(heads(recent())) == 10
    assert len(heads(recent(limit=3))) == 3
    assert len(heads(recent(limit=100))) == 20        # 상한 20 (context_search 와 같다)
    assert len(heads(recent(limit=0))) == 1


def test_recent_repo_filter(database):
    publish(ingest(1, "2026-11-20T00:00:00Z"))
    af = ingest(2, "2026-11-21T00:00:00Z", repo="example-org/airflow-dags")
    publish(af)
    [line] = heads(recent(repo="example-org/airflow-dags"))
    assert line.startswith(f"- [subject {af}] example-org/airflow-dags#2 ")
    assert "공개된 맥락이 없다" in recent(repo="example-org/unknown")


def test_recent_excludes_unexposed_contexts(database):
    shown = ingest(1, "2026-11-20T00:00:00Z")
    publish(shown)
    pending = ingest(2, "2026-11-22T00:00:00Z")      # 공개 전 revision 만 있는 맥락
    store.add_revision(pending, action="draft", markdown="## 왜\n- 대기", question=None, quality="ok", refs=[],
                       agent_model="x", inputs_digest="d", publish=False)
    pulled = ingest(3, "2026-11-23T00:00:00Z")       # 공개를 내린 맥락
    store.unpublish(pulled, publish(pulled), by="author-b")
    ingest(4, "2026-11-24T00:00:00Z")                 # 맥락이 아직 없는 PR
    [line] = heads(recent())
    assert line.startswith(f"- [subject {shown}] ")


def test_recent_without_opened_at_or_summary(database):
    sid = ingest(12, "2026-11-25T06:02:41Z", repo="example-org/airflow-dags", opened=None, title="옛 변경")
    publish(sid)                                      # 요약 섹션 없음 (0.9.0 전 맥락)
    assert recent() == f"- [subject {sid}] example-org/airflow-dags#12 (머지 2026-11-25 15:02) 옛 변경"


def test_recent_head_matches_search_line_regex(database):
    a = ingest(776, "2026-11-25T06:02:41Z", title="검색 응답 개선")
    publish(a, summary="- 요약")
    b = ingest(12, "2026-11-20T00:00:00Z", opened=None, title="검색 사소한 변경")
    publish(b, "## 왜\n- 검색 오타", action="recommend_skip", question="오타 수정")
    out = recent()
    found = [HEAD.match(h[2:]).groups() for h in heads(out)]
    assert found == [
        (str(a), "example-org/platform", "776", "2026-11-24 15:45", "2026-11-25 15:02", None),
        (str(b), "example-org/platform", "12", None, "2026-11-20 09:00", "사소함"),
    ]
    # 같은 PR 의 검색 줄과 머리(제목 앞까지)가 글자 그대로 같다
    search = asyncio.run(mcp_server.context_search("검색"))
    for h in heads(out):
        m = HEAD.match(h[2:])
        assert any(s.startswith(h[:m.end() + 2]) for s in search.splitlines())
    # 요약 줄은 들여 써서 머리 정규식에 걸리지 않는다
    assert [line for line in out.splitlines() if not line.startswith("- ")] == ["  - 요약"]


def test_recent_records_usage(database):
    sid = ingest(1, "2026-11-20T00:00:00Z")
    publish(sid)
    recent(limit=5, repo="example-org/platform")
    [row] = store.usage_rows()
    assert (row["source"], row["tool"], row["query"], row["result_ids"]) == (
        "mcp", "context_recent", "limit=5 repo=example-org/platform", f"[{sid}]")


def test_recent_over_mcp_http(database, mcp_client):
    sid = ingest(7, "2026-11-20T00:00:00Z", title="HTTP 경로")
    publish(sid, summary="- 요약")
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
    headers = {**HEADERS, "Mcp-Name": "context_recent"}
    with TestClient(mcp_client, client=("127.0.0.1", 1)) as local:
        for args in ({}, {"limit": 5, "repo": "example-org/platform"}):
            r = local.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "context_recent", "arguments": args, "_meta": meta}})
            assert r.status_code == 200
            assert r.json()["result"]["content"][0]["text"].endswith("HTTP 경로\n  - 요약")
