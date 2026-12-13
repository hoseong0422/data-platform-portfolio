"""UI: 로그인 요구, 본인 PR 만 수정, CSRF, 확인·이유 입력·직접 편집·공개 내리기, 마크다운 이스케이프."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from contexthub import store, ui
from contexthub.app import app
from test_store import ingest

OWNER = {"email": "a@example.com", "name": "A", "github_login": "Author-A"}
OTHER = {"email": "b@example.com", "name": "B", "github_login": "author-b"}


@pytest.fixture()
def client():
    return TestClient(app, client=("10.0.0.5", 1), follow_redirects=False)   # 게이트웨이 경유와 같은 원격 주소


def login(monkeypatch, user, csrf="t0k"):
    monkeypatch.setattr(ui, "_user", lambda request: user)
    monkeypatch.setattr(ui, "_expected_csrf", lambda request: csrf)


def subject(action="ask_why", markdown="## 결정\n- 무언가 바꿈"):
    sid = ingest(21, author="Author-A", title="P001 수정")
    rid = store.add_revision(sid, action=action, markdown=markdown, question="왜 바꿨나요?" if action == "ask_why" else None,
                             quality="missing" if action == "ask_why" else "ok", refs=["dags/prd/P001_a.py"],
                             agent_model="m", inputs_digest="d", publish=True)
    return sid, rid


def test_requires_login(client, database):
    r = client.get("/ui")
    assert r.status_code == 303 and r.headers["location"].startswith("/auth/login?next=/ui")
    assert client.post("/mcp", json={}).status_code == 401          # MCP 는 세션이 아니라 ID 토큰으로만


def test_home_lists_my_needs_why(client, database, monkeypatch):
    sid, _ = subject()
    login(monkeypatch, OWNER)
    r = client.get("/ui")
    assert r.status_code == 200 and "근거 필요" in r.text and f"/ui/contexts/{sid}" in r.text and "왜 바꿨나요?" in r.text


def test_list_filters(client, database, monkeypatch):
    subject()
    login(monkeypatch, OTHER)
    assert "P001 수정" in client.get("/ui/contexts?state=needs_why&asset=P001").text
    assert "P001 수정" not in client.get("/ui/contexts?state=documented").text


def test_non_owner_cannot_modify(client, database, monkeypatch):
    sid, rid = subject()
    login(monkeypatch, OTHER)
    html = client.get(f"/ui/contexts/{sid}").text
    assert "PR 작성자(Author-A)가 제출하면" in html and "에이전트에게 반영 요청" not in html and "💬" in html
    assert client.post(f"/ui/contexts/{sid}/hide", data={"csrf": "t0k", "revision_id": rid}).status_code == 403


def test_csrf_required(client, database, monkeypatch):
    sid, rid = subject()
    login(monkeypatch, OWNER)
    assert client.post(f"/ui/contexts/{sid}/hide", data={"csrf": "wrong", "revision_id": rid}).status_code == 403


def test_owner_reason_enqueues_revise(client, database, monkeypatch):
    sid, rid = subject()
    login(monkeypatch, OWNER)
    r = client.post(f"/ui/contexts/{sid}/reason", data={"csrf": "t0k", "text": "키 유출 위험 때문에 WI 로 바꿨다"})
    assert r.status_code == 303
    assert store.author_inputs(sid)[0]["kind"] == "answer"
    job = store.claim_job()
    assert job["kind"] == "revise" and job["subject_id"] == sid


def test_no_confirm_button_and_owner_hide(client, database, monkeypatch):
    sid, rid = subject(action="draft")
    login(monkeypatch, OWNER)
    html = client.get(f"/ui/contexts/{sid}").text
    assert "이대로 확인" not in html and "정리됨" in html and "출처: 에이전트가 PR 자료로 작성" in html
    assert client.post(f"/ui/contexts/{sid}/confirm", data={"csrf": "t0k", "revision_id": rid}).status_code in (404, 405)
    sid2 = ingest(22, author="Author-A")
    rid2 = store.add_revision(sid2, action="draft", markdown="m", question=None, quality="ok", refs=[],
                              agent_model="m", inputs_digest="d", publish=True)
    client.post(f"/ui/contexts/{sid2}/hide", data={"csrf": "t0k", "revision_id": rid2})
    assert store.pull_bundle(sid2)["current"] is None


def test_markdown_html_is_escaped(client, database, monkeypatch):
    sid, _ = subject(action="draft", markdown="## 왜\n<script>alert(1)</script>")
    login(monkeypatch, OTHER)
    html = client.get(f"/ui/contexts/{sid}").text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


def _line_of(sid, text):
    md = store.pull_bundle(sid)["current"]["markdown"].split("\n")
    return next(i for i, l in enumerate(md) if text in l)


def test_direct_edit_is_gone(client, database, monkeypatch):
    sid, _ = subject(action="draft")
    login(monkeypatch, OWNER)
    assert "본문 직접 편집" not in client.get(f"/ui/contexts/{sid}").text
    assert client.post(f"/ui/contexts/{sid}/edit", data={"csrf": "t0k", "markdown": "x"}).status_code in (404, 405)


def test_anyone_comments_only_owner_submits(client, database, monkeypatch):
    sid, rid = subject(action="draft")
    n = _line_of(sid, "무언가 바꿈")
    login(monkeypatch, OTHER)
    r = client.post(f"/ui/contexts/{sid}/comments", data={"csrf": "t0k", "revision_id": rid, "line_no": n,
                                                          "body": "WI 로 부르자 token=abcd1234secret"})
    assert r.status_code == 303
    [c] = store.comments(sid)
    assert c["status"] == "pending" and c["quote"] == "- 무언가 바꿈" and "abcd1234secret" not in c["body"]
    assert client.post(f"/ui/contexts/{sid}/review", data={"csrf": "t0k"}).status_code == 403     # 동료는 제출 불가
    html = client.get(f"/ui/contexts/{sid}").text
    assert "제출 대기" in html and "작성자가 제출하면 반영" in html
    login(monkeypatch, OWNER)
    assert "검토 제출 (코멘트 1개)" in client.get(f"/ui/contexts/{sid}").text
    client.post(f"/ui/contexts/{sid}/review", data={"csrf": "t0k"})
    assert store.comments(sid)[0]["status"] == "submitted"
    job = store.claim_job()
    assert job["kind"] == "revise" and job["dedupe_key"].startswith(f"review:{rid}:")


def test_comment_limits(client, database, monkeypatch):
    sid, rid = subject(action="draft")
    login(monkeypatch, OTHER)
    client.post(f"/ui/contexts/{sid}/comments", data={"csrf": "t0k", "revision_id": rid, "body": "x" * 1001})
    assert store.comments(sid) == []
    for i in range(23):
        store.add_comment(sid, rid, None, None, f"c{i}", "b@example.com")
    key, n, rest = store.submit_review(sid, rid)
    assert (n, rest) == (20, 3)


def test_dismiss_permissions(client, database, monkeypatch):
    sid, rid = subject(action="draft")
    cid = store.add_comment(sid, rid, None, None, "의견", "b@example.com")
    login(monkeypatch, {"email": "c@example.com", "name": "C", "github_login": "c"})
    assert client.post(f"/ui/contexts/{sid}/comments/{cid}/dismiss", data={"csrf": "t0k"}).status_code == 403
    login(monkeypatch, OWNER)
    client.post(f"/ui/contexts/{sid}/comments/{cid}/dismiss", data={"csrf": "t0k"})
    assert store.comment(cid)["status"] == "dismissed"


def test_results_and_outdated_after_new_version(database):
    sid, rid = subject(action="draft")
    a = store.add_comment(sid, rid, 0, "# x", "고쳐줘", "b@example.com")
    b = store.add_comment(sid, rid, None, None, "이것도", "b@example.com")
    store.submit_review(sid, rid)
    late = store.add_comment(sid, rid, None, None, "제출 후에 단 것", "b@example.com")
    store.add_revision(sid, action="draft", markdown="new", question=None, quality="ok", refs=[], agent_model="m",
                       inputs_digest="d", publish=True)
    store.apply_comment_results([{"id": a, "status": "applied", "note": "반영"}], [a, b])
    got = {c["id"]: (c["status"], c["result_note"]) for c in store.comments(sid)}
    assert got[a] == ("applied", "반영") and got[b][0] == "partial" and got[late][0] == "outdated"
    assert "코멘트" in store.pull_bundle(sid)["current"]["markdown"] or store.pull_bundle(sid)["has_author_input"]


def test_comment_only_on_section_body(client, database, monkeypatch):
    md = "# P001 수정\nPR #21 · 머지 2026-11-01 · 작성 Author-A\n\n## 왜\n이유 한 줄\n\n## 결정 / 바꾼 것\n- 무언가 바꿈\n\n근거: PR 본문"
    sid, rid = subject(action="draft", markdown=md)
    login(monkeypatch, OTHER)
    html = client.get(f"/ui/contexts/{sid}").text
    assert html.count('title="이 줄에 코멘트"') == 2                     # 본문 두 줄에만
    lines = md.split("\n")
    for n, ok in [(0, False), (1, False), (3, False), (4, True), (6, False), (7, True), (9, False)]:
        client.post(f"/ui/contexts/{sid}/comments", data={"csrf": "t0k", "revision_id": rid, "line_no": n, "body": lines[n]})
        assert any(c["line_no"] == n for c in store.comments(sid)) is ok, n
