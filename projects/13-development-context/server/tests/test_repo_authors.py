"""레포별 작성자 제한 (D-51): 목록에 있는 레포는 지정한 작성자의 PR 만 수집한다."""

from __future__ import annotations

import asyncio

from contexthub import pipeline, store
from contexthub.config import Settings, settings

SHARED = "example-org/k8s-manifests"
OPEN = "example-org/airflow-dags"


def _pr(number, author, merged="2999-01-01T00:00:00Z"):
    return {"number": number, "merged_at": merged, "updated_at": merged,
            "merge_commit_sha": f"{number:040d}", "user": {"login": author}}


class FakeGitHub:
    def __init__(self, pulls):
        self.pulls = pulls

    async def repo(self, full_name):
        return {"id": {SHARED: 10, OPEN: 20}[full_name]}

    async def closed_pulls(self, full_name, page):
        return self.pulls[full_name] if page == 1 else []


def test_collects_author_filters_only_listed_repos(monkeypatch):
    monkeypatch.setattr(settings, "repo_authors", {SHARED: ["author-a-ORG", "hyeon-seungjae"]})
    assert settings.collects_author(SHARED, "author-a-org")          # 대소문자 무시
    assert settings.collects_author(SHARED, "hyeon-seungjae")
    assert not settings.collects_author(SHARED, "someone-else")
    assert not settings.collects_author(SHARED, None)
    assert settings.collects_author(OPEN, "someone-else")               # 목록에 없는 레포는 전부


def test_repo_authors_from_env(monkeypatch):
    monkeypatch.setenv("CONTEXTHUB_REPO_AUTHORS", '{"%s": ["a", "b"]}' % SHARED)
    assert Settings().repo_authors == {SHARED: ["a", "b"]}


def test_poll_skips_other_authors_in_restricted_repo(database, monkeypatch):
    monkeypatch.setattr(settings, "repos", [SHARED, OPEN])
    monkeypatch.setattr(settings, "repo_authors", {SHARED: ["author-a-ORG", "hyeon-seungjae"]})
    ingested: list[tuple[str, int]] = []

    async def fake_ingest(gh, full_name, number, *, enqueue=True):
        ingested.append((full_name, number))
        return 0

    monkeypatch.setattr(pipeline, "ingest_pull", fake_ingest)
    gh = FakeGitHub({
        SHARED: [_pr(3, "author-a-ORG"), _pr(2, "kohyunah-org"), _pr(1, "hyeon-seungjae")],
        OPEN: [_pr(5, "kohyunah-org")],
    })
    assert asyncio.run(pipeline.poll_once(gh)) == 3
    assert sorted(ingested) == [(OPEN, 5), (SHARED, 1), (SHARED, 3)]
    assert store.cursor(store.ensure_repo(settings.github_host, 10, SHARED))["last_poll_at"]
