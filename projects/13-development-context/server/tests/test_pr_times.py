"""검색 줄의 PR 참조와 생성, 머지 시각 (0.15.0, D-55).

플러그인과 에이전트가 검색 결과 한 줄만으로 context_get_pr(repo, number) 를 부르고 시각을 읽을 수 있어야 한다.
"""

from __future__ import annotations

import asyncio

from contexthub import cli, mcp_server, store
from contexthub.extract import FileChange
from contexthub.rendering import kst, render_for_reader
from test_store import gh_pr

MERGED = "2026-11-25T06:02:41Z"      # KST 2026-11-25 15:02
OPENED = "2026-11-24T01:11:05Z"      # KST 2026-11-24 10:11
REPO_IDS = {"example-org/airflow-dags": 1, "example-org/platform": 2}


def ingest(number, *, repo="example-org/platform", opened=OPENED, **kw):
    rid = store.ensure_repo("github.com", REPO_IDS[repo], repo)
    pr = gh_pr(number, merged=MERGED, **kw)
    if opened:
        pr["created_at"] = opened
    return store.upsert_pull(rid, pr, [FileChange("contexthub/x.py", "modified")], [("module", "contexthub")],
                             [], [])


def publish(sid, markdown):
    store.add_revision(sid, action="draft", markdown=markdown, question=None, quality="ok", refs=[],
                       agent_model="x", inputs_digest="d", publish=True)


def call(fn, *a):
    return asyncio.run(fn(*a))


def test_kst():
    assert kst(MERGED) == "2026-11-25 15:02"
    assert kst("2026-11-24T20:30:00Z") == "2026-11-25 05:30"      # 날짜가 바뀌는 시각
    assert kst(None) == "-"


def test_upsert_keeps_opened_at_when_payload_lacks_it(database):
    sid = ingest(776)
    assert store.pull_bundle(sid)["opened_at"] == OPENED
    ingest(776, opened=None)                                       # created_at 없는 응답으로 다시 수집해도 유지
    assert store.pull_bundle(sid)["opened_at"] == OPENED


def test_search_line_has_full_repo_ref_and_kst_times(database):
    sid = ingest(776, title="TICKET 검색 응답 개선")
    publish(sid, "## 왜\n검색 결과에 PR 번호가 없다")
    old = ingest(12, repo="example-org/airflow-dags", title="옛 검색 변경", opened=None)
    publish(old, "## 왜\n검색 순위")
    out = call(mcp_server.context_search, "검색 번호")
    lines = out.splitlines()
    assert lines[0] == (f"- [subject {sid}] example-org/platform#776 (생성 2026-11-24 10:11, 머지 2026-11-25 15:02)"
                        " TICKET 검색 응답 개선 (일치 2/2) — ## 왜 [검색] 결과에 PR 번호가 없다")
    # 생성 시각을 아직 채우지 않은 PR 은 머지만
    assert lines[1].startswith(f"- [subject {old}] example-org/airflow-dags#12 (머지 2026-11-25 15:02) 옛 검색 변경 (일치 1/2)")
    # 줄의 owner/name#번호 를 그대로 context_get_pr 에 넣으면 맥락이 나온다
    assert "검색 결과에 PR 번호가 없다" in call(mcp_server.context_get_pr, "example-org/platform", 776)


def test_search_line_keeps_state_label(database):
    sid = ingest(5, title="근거 없는 변경")
    store.add_revision(sid, action="ask_why", markdown="## 결정\n- 바꿈", question="왜?", quality="missing",
                       refs=[], agent_model="x", inputs_digest="d", publish=True)
    [line] = call(mcp_server.context_search, "바꿈").splitlines()
    assert "example-org/platform#5 (생성 2026-11-24 10:11, 머지 2026-11-25 15:02) [근거 필요] 근거 없는 변경 — " in line


def test_reader_head_is_refreshed_for_old_stored_markdown(database):
    # 0.15.0 전 맥락은 본문에 날짜만 있는 메타 줄이 박혀 있다. 조회할 때 지금 값으로 바꾼다
    sid = ingest(776, author="Author-A", opened=None)
    publish(sid, "# 제목\nPR #776 · 머지 2026-11-25 · 작성 Author-A\n자산: module contexthub\n\n## 왜\n- 이유")
    out = render_for_reader(store.pull_bundle(sid))
    assert "\nPR #776 · 머지 2026-11-25 15:02 · 작성 Author-A\n자산: module contexthub\n" in out
    store.set_opened_at(sid, OPENED)                                # 백필 뒤
    out = call(mcp_server.context_get_pr, "example-org/platform", 776)
    assert "\nPR #776 · 생성 2026-11-24 10:11 · 머지 2026-11-25 15:02 · 작성 Author-A\n" in out
    assert out.count("PR #776 · ") == 1
    # 같은 렌더링을 쓰는 자산 이력도 같은 줄이 나온다
    assert "PR #776 · 생성 2026-11-24 10:11 · 머지 2026-11-25 15:02" in call(mcp_server.context_asset_history, "contexthub")


def test_reader_head_leaves_section_lines_alone(database):
    # 섹션 안에서 PR 번호로 시작하는 줄이나, 작성자가 메타 줄을 지운 본문은 바꾸지 않는다
    sid = ingest(9, opened=None)
    publish(sid, "# 제목\n\n## 왜\nPR #9 · 머지 이전에 논의함")
    assert "PR #9 · 머지 이전에 논의함" in render_for_reader(store.pull_bundle(sid))


def test_unpublished_pr_head_uses_new_meta(database):
    sid = ingest(10, author="Author-A")
    out = render_for_reader(store.pull_bundle(sid))
    assert "PR #10 · 생성 2026-11-24 10:11 · 머지 2026-11-25 15:02 · 작성 Author-A" in out


class FakeGitHub:
    def __init__(self, created: dict[int, str | None], fail: set[int] = frozenset()):
        self.created, self.fail, self.calls = created, fail, []

    async def pull(self, full_name, number):
        self.calls.append((full_name, number))
        if number in self.fail:
            raise RuntimeError("404")
        return {"number": number, "created_at": self.created.get(number)}


def test_backfill_pr_times(database, capsys):
    a = ingest(1, opened=None)
    b = ingest(2, opened=None)
    c = ingest(3, opened=None, repo="example-org/airflow-dags")
    done = ingest(4)                                               # 이미 채워진 PR 은 대상이 아니다
    gh = FakeGitHub({1: OPENED, 2: "2026-11-20T00:00:00Z", 3: OPENED}, fail={2})

    asyncio.run(cli._backfill_pr_times(None, 1000, True, gh))      # dry-run: 읽기만
    assert {n for _, n in gh.calls} == {1, 2, 3}
    assert all(store.pull_bundle(s)["opened_at"] is None for s in (a, b, c))
    assert "example-org/platform#1 생성 2026-11-24 10:11" in capsys.readouterr().out

    asyncio.run(cli._backfill_pr_times("example-org/platform", 1000, False, gh))
    assert store.pull_bundle(a)["opened_at"] == OPENED
    assert store.pull_bundle(b)["opened_at"] is None                # 실패는 다음 실행에서 다시
    assert store.pull_bundle(c)["opened_at"] is None                # --repo 밖
    assert store.pull_bundle(done)["opened_at"] == OPENED
    assert "1건 저장, 실패 1건" in capsys.readouterr().out
    assert sorted(p["number"] for p in store.pulls_without_opened_at()) == [2, 3]
