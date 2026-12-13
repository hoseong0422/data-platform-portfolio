"""PR 본문 다시 읽기 (0.14.0, D-52): 바뀐 본문만 다시 쓰고, 작업 키를 다시 뽑고, 작성자만 누른다."""

from __future__ import annotations

from fastapi.testclient import TestClient

from contexthub import agent, pipeline, store, ui
from contexthub.app import app
from contexthub.extract import FileChange
from test_store import gh_pr, ingest
from test_ui import OTHER, OWNER, login

REPO = "example-org/airflow-dags"


class FakeGitHub:
    def __init__(self, title="P001 수정", body=""):
        self.title, self.body, self.calls = title, body, 0

    async def pull(self, full_name, number):
        self.calls += 1
        pr = gh_pr(number, author="Author-A", title=self.title, body=self.body)
        pr["base"]["repo"] = {"id": 1}
        return pr

    async def pull_files(self, full_name, number):
        return [FileChange("dags/prd/P001_a.py", "modified")]


def published(body="원래 본문"):
    sid = ingest(21, author="Author-A", title="P001 수정", body=body)
    store.add_revision(sid, action="draft", markdown="## 결정\n- 무언가 바꿈", question=None, quality="ok",
                       refs=[], agent_model="m", inputs_digest="d", publish=True)
    return sid


async def test_unchanged_body_does_not_run_agent(database):
    sid = published()
    assert await pipeline.refresh_body(FakeGitHub(body="원래 본문"), sid) is False
    assert store.claim_job() is None


async def test_changed_body_is_saved_and_revised(database):
    sid = published()
    gh = FakeGitHub(body="PROJ-1234 키 유출 위험 때문에 WI 로 바꿨다")
    assert await pipeline.refresh_body(gh, sid) is True
    b = store.pull_bundle(sid)
    assert b["body"].startswith("PROJ-1234") and "PROJ-1234" in [w["key"] for w in b["work_items"]]
    job = store.claim_job()
    assert job["kind"] == "revise" and job["dedupe_key"].startswith(pipeline.REFRESH_PREFIX)
    # 같은 버전·같은 본문으로 다시 눌러도 job 을 또 만들지 않는다 (이미 저장돼 "변경 없음")
    assert await pipeline.refresh_body(gh, sid) is False


async def test_redacted_only_change_is_ignored(database):
    sid = published(body="token=abcd1234secret")
    assert await pipeline.refresh_body(FakeGitHub(body="token=zzzz9999other1"), sid) is False


def test_prompt_says_body_was_refreshed():
    from test_agent import job_input
    ji = job_input()
    ji.previous_markdown = "## 결정\n- 이전"
    assert "머지 뒤 PR 제목·본문을 고쳤다" not in agent.build_prompt(ji)
    ji.body_refreshed = True
    assert "머지 뒤 PR 제목·본문을 고쳤다" in agent.build_prompt(ji)


def test_ui_owner_only(database, monkeypatch):
    sid = published()
    monkeypatch.setattr(app.state, "gh", FakeGitHub(body="새 본문"), raising=False)
    client = TestClient(app, client=("10.0.0.5", 1), follow_redirects=False)
    login(monkeypatch, OTHER)
    assert "PR 본문 다시 읽기" not in client.get(f"/ui/contexts/{sid}").text
    assert client.post(f"/ui/contexts/{sid}/refresh-body", data={"csrf": "t0k"}).status_code == 403
    login(monkeypatch, OWNER)
    assert "PR 본문 다시 읽기" in client.get(f"/ui/contexts/{sid}").text
    assert client.post(f"/ui/contexts/{sid}/refresh-body", data={"csrf": "bad"}).status_code == 403
    r = client.post(f"/ui/contexts/{sid}/refresh-body", data={"csrf": "t0k"})
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert store.claim_job()["kind"] == "revise"


def test_ui_github_failure_is_reported(database, monkeypatch):
    sid = published()

    class Broken(FakeGitHub):
        async def pull(self, full_name, number):
            raise RuntimeError("502")

    monkeypatch.setattr(app.state, "gh", Broken(), raising=False)
    login(monkeypatch, OWNER)
    r = TestClient(app, client=("10.0.0.5", 1), follow_redirects=False).post(
        f"/ui/contexts/{sid}/refresh-body", data={"csrf": "t0k"})
    assert r.status_code == 303 and store.claim_job() is None
