"""결정 변경(바뀜, D-45): 앞선 맥락 비교 대상, 에이전트 판정 검증, 표시, 기존 맥락 판정 명령."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from contexthub import agent, cli, store, ui
from contexthub.app import app
from contexthub.extract import FileChange
from contexthub.rendering import render_for_reader
from test_agent import OUT, FakeClient, job_input, resp
from test_store import gh_pr


def pr(number, merged, assets=(("dag", "P001"),), work_items=(("TICKET", "title"),), md=None):
    rid = store.ensure_repo("github.com", 1, "example-org/airflow-dags")
    sid = store.upsert_pull(rid, gh_pr(number, title=f"PR{number}", merged=merged),
                            [FileChange("dags/prd/P001_a.py", "modified")], list(assets), list(work_items), [])
    store.add_revision(sid, action="draft", markdown=md or f"## 결정\n- PR{number} 결정", question=None, quality="ok",
                       refs=[], agent_model="m", inputs_digest="d", publish=True)
    return sid


def test_prior_and_later_follow_merge_order(database):
    a = pr(1, "2026-10-01T00:00:00Z")
    b = pr(2, "2026-10-02T00:00:00Z")
    c = pr(3, "2026-10-03T00:00:00Z", assets=(("module", "dags"),), work_items=())
    d = pr(4, "2026-10-04T00:00:00Z", assets=(("module", "dags"),), work_items=())
    assert [p["number"] for p in store.prior_contexts(b)] == [1]
    assert store.prior_contexts(a) == []
    assert [r["number"] for r in store.later_changes(a)] == [2]          # 같은 DAG·작업 키만
    assert [p["number"] for p in store.prior_contexts(d)] == [3]          # 비교 대상에는 module 도 들어간다
    assert store.later_changes(c) == []                                    # '이후 변경' 안내에는 module 을 넣지 않는다


def test_valid_changes_keeps_only_given_priors():
    priors = [{"subject_id": 5, "full_name": "o/r", "number": 1}]
    got = agent.valid_changes([{"pr": "[o/r#1]", "what": "A → B"}, {"pr": "o/r#99", "what": "x"},
                               {"pr": "o/r#1", "what": " "}, {"pr": "o/r#1", "what": "C → D"}], priors)
    assert got == [(5, "A → B; C → D")]                                   # 같은 대상의 여러 줄은 한 행으로


async def test_draft_returns_validated_changes():
    priors = [{"subject_id": 5, "full_name": "o/r", "number": 1, "title": "앞 PR", "markdown": "## 결정\n- A",
               "merged_at": "2026-10-01"}]
    out = {**OUT, "changes": [{"pr": "o/r#1", "what": "A → B"}, {"pr": "o/r#2", "what": "없는 PR"}]}
    client = FakeClient([resp("end_turn", [type("T", (), {"type": "text", "text": json.dumps(out)})()])])
    d = await agent.draft(None, job_input(priors=priors), client)
    assert d.changes == [(5, "A → B")]
    prompt = client.calls[0]["messages"][0]["content"]
    assert "<prior_contexts>" in prompt and "[o/r#1] 앞 PR" in prompt


def test_reader_and_ui_show_changed_by_and_later(database, monkeypatch):
    a = pr(1, "2026-10-01T00:00:00Z")
    b = pr(2, "2026-10-02T00:00:00Z")
    pr(3, "2026-10-03T00:00:00Z")
    store.set_changes(b, [(a, "직접 편집 → 줄 코멘트")], "m")
    text = render_for_reader(store.pull_bundle(a))
    assert "🔄 #2(PR2) 에서 바뀜: 직접 편집 → 줄 코멘트 (에이전트 판정)" in text
    assert "이후 같은 DAG·테이블·작업 키를 바꾼 PR: #3 " in text           # #2 는 바뀜으로 이미 보였다
    monkeypatch.setattr(ui, "_user", lambda request: {"email": "b@example.com", "name": "B", "github_login": None})
    html = TestClient(app, client=("10.0.0.5", 1)).get(f"/ui/contexts/{a}").text
    assert "에서 바뀜: 직접 편집 → 줄 코멘트" in html and "airflow-dags#3" in html
    store.set_changes(b, [], "m")                                            # 다시 판정하면 통째로 바뀐다
    assert store.pull_bundle(a)["changed_by"] == []


async def test_cli_detect_changes(database, monkeypatch):
    a = pr(1, "2026-10-01T00:00:00Z")
    b = pr(2, "2026-10-02T00:00:00Z")
    seen = []

    async def fake(markdown, priors, client=None):
        seen.append(markdown)
        return [(priors[0]["subject_id"], "A → B")], "claude-opus-5-5"
    monkeypatch.setattr(agent, "judge_changes", fake)
    await cli._detect_changes(limit=10, dry_run=True)
    assert seen == ["## 결정\n- PR2 결정"] and store.pull_bundle(a)["changed_by"] == []
    await cli._detect_changes(limit=10, dry_run=False)
    assert [(r["number"], r["what"]) for r in store.pull_bundle(a)["changed_by"]] == [(2, "A → B")]
    assert store.pull_bundle(b)["changed_by"] == []
