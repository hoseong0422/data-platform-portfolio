"""세션 백필 (D-40) — 서버는 본인의 "근거 필요" 맥락에만 과거 세션 발췌를 받고, 다시 쓴 뒤 지운다.
클라이언트는 hook 과 같은 구간(직전 PR 주소 ~ 이 PR 주소)과 PR 브랜치로 대화를 찾는다."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from contexthub import agent, auth, pipeline, store
from contexthub.app import app
from test_store import ingest

CLIENT = Path(__file__).resolve().parents[2] / "client"
ME = auth.Identity("a@example.com", "Author-A")


@pytest.fixture()
def remote(monkeypatch):
    monkeypatch.setattr(auth, "verify", lambda t: ME if t == "good" else (_ for _ in ()).throw(auth.AuthError("bad")))
    return TestClient(app, client=("10.0.0.9", 1))


def publish(number, action, author="Author-A"):
    sid = ingest(number, author=author)
    rid = store.add_revision(sid, action=action, markdown="## 결정\n- 바꿈", question="왜?" if action == "ask_why" else None,
                             quality="missing" if action == "ask_why" else "ok", refs=[], agent_model="m",
                             inputs_digest="d", publish=True)
    return sid, rid


def post(remote, number, token="good"):
    return remote.post("/v1/excerpts", headers={"Authorization": f"Bearer {token}"}, json={
        "repo": "example-org/airflow-dags", "pr_number": number, "github_login": "via-token",
        "session_ref": "backfill:s1", "text": "[user] 키 방식으로 되돌린 건 pod 사이 전달 때문", "backfill": True})


def test_only_my_needs_why_contexts_are_listed(database, remote):
    publish(1, "ask_why")
    publish(2, "draft")
    publish(3, "ask_why", author="someone-else")
    assert remote.get("/v1/my-contexts?state=needs_why").status_code == 401
    r = remote.get("/v1/my-contexts?state=needs_why", headers={"Authorization": "Bearer good"}).json()
    assert r["github_login"] == "Author-A"
    assert [(c["number"], c["head_ref"], c["state"]) for c in r["contexts"]] == [(1, "PROJ-1234", "needs_why")]


def test_backfill_accepted_only_for_my_needs_why(database, remote):
    sid, rid = publish(1, "ask_why")
    publish(2, "draft")
    publish(3, "ask_why", author="someone-else")
    assert post(remote, 2).json() == {"accepted": False, "reason": "근거 필요 상태가 아님"}
    assert post(remote, 3).json() == {"accepted": False, "reason": "본인 PR 이 아님"}
    assert post(remote, 99).json() == {"accepted": False, "reason": "수집되지 않은 PR"}
    first = post(remote, 1).json()
    assert first["accepted"] and first["queued"]
    assert post(remote, 1).json()["queued"] is False          # 같은 버전에는 job 하나
    job = store.claim_job()
    assert job["kind"] == "revise" and job["dedupe_key"] == f"session:{rid}"
    assert store.excerpts_for(sid) and store.claim_job() is None


def test_session_revise_purges_excerpts(database, remote, monkeypatch):
    sid, rid = publish(1, "ask_why")
    post(remote, 1)
    job = store.claim_job()
    seen = {}

    async def gather(gh, subject_id):
        seen["excerpts"] = store.excerpts_for(subject_id)
        return agent.JobInput(bundle=store.pull_bundle(subject_id), files=[], commits=[], excerpts=seen["excerpts"],
                              author_inputs=[], previous_markdown=None, related=[])

    class D:
        action, sections, refs, model, inputs_digest, question = "draft", {"why": "pod 사이 전달 때문(작성 세션)"}, [], "m", "d", None
        skip_reason, review_notes, comment_results, why_sources, usage, changes = None, [], [], ["session_excerpt"], {}, []

    async def draft(gh, ji):
        return D()

    monkeypatch.setattr(agent, "gather", gather)
    monkeypatch.setattr(agent, "draft", draft)
    asyncio.run(pipeline.run_job(None, job))
    assert seen["excerpts"] and store.excerpts_for(sid) == []          # 썼고, 지웠다
    assert store.state_of(store.pull_bundle(sid)["current"]) == "documented"


# ---------------------------------------------------------------- 클라이언트 연결 판정
@pytest.fixture()
def bs(monkeypatch):
    monkeypatch.syspath_prepend(str(CLIENT / "hooks"))
    monkeypatch.syspath_prepend(str(CLIENT))
    spec = importlib.util.spec_from_file_location("backfill_sessions", CLIENT / "backfill_sessions.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    for m in ("_common", "_excerpt", "_redaction"):
        sys.modules.pop(m, None)


def _line(role, text, ts, branch="feat-x", cwd="/w/airflow-dags", tool=False):
    if tool:
        return json.dumps({"type": "user", "toolUseResult": {}, "timestamp": ts, "gitBranch": branch, "cwd": cwd,
                           "message": {"role": "user", "content": [{"type": "tool_result", "content": text}]}})
    return json.dumps({"type": role, "timestamp": ts, "gitBranch": branch, "cwd": cwd,
                       "message": {"role": role, "content": [{"type": "text", "text": text}]}})


def test_client_segments_like_hook_and_matches_branch(bs, tmp_path):
    url = "https://github.com/example-org/airflow-dags/pull/"
    f = tmp_path / "projects" / "p" / "s1.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("\n".join([
        _line("user", "앞 PR 작업 이유 A", "2026-10-20T01:00:00Z"),
        _line("user", f"created {url}10", "2026-10-20T01:05:00Z", tool=True),
        _line("user", "이번 PR 은 OOM 때문에 되돌린다", "2026-10-20T02:00:00Z"),
        _line("assistant", "알겠습니다", "2026-10-20T02:01:00Z"),
        _line("user", f"created {url}11", "2026-10-20T02:05:00Z", tool=True),
        _line("user", "머지 뒤 잡담", "2026-10-20T09:00:00Z"),
    ]) + "\n")
    g = tmp_path / "projects" / "p" / "s2.jsonl"           # 주소 없이 브랜치로만 연결
    g.write_text("\n".join([
        _line("user", "브랜치 작업: 파티션 이유", "2026-10-21T01:00:00Z", branch="feat-y"),
        _line("user", "main 에서 한 다른 일", "2026-10-21T01:10:00Z", branch="main"),
    ]) + "\n")
    prs = [{"repo": "example-org/airflow-dags", "number": 11, "head_ref": "feat-x", "merged_at": "2026-10-20T03:00:00Z"},
           {"repo": "example-org/airflow-dags", "number": 12, "head_ref": "feat-y", "merged_at": "2026-10-22T00:00:00Z"},
           {"repo": "example-org/airflow-dags", "number": 13, "head_ref": "main", "merged_at": "2026-10-22T00:00:00Z"}]
    found = bs.match(prs, bs.transcripts([tmp_path], 3650), ["example-org/airflow-dags"])
    [s11] = found[("example-org/airflow-dags", 11)]
    assert s11["basis"] == "url" and [m["text"] for m in s11["msgs"]] == ["이번 PR 은 OOM 때문에 되돌린다", "알겠습니다"]
    [s12] = found[("example-org/airflow-dags", 12)]
    assert s12["basis"] == "branch" and [m["text"] for m in s12["msgs"]] == ["브랜치 작업: 파티션 이유"]
    assert ("example-org/airflow-dags", 13) not in found               # main 브랜치로는 연결하지 않는다
    text = bs.build_text([s11])
    assert "이번 PR 은 OOM" in text and "created" not in text and "앞 PR" not in text
