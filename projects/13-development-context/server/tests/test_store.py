"""store 규칙: 멱등 수집, job 중복 방지, 오래된 버튼 차단, 발췌 귀속·폐기, 검색."""

from __future__ import annotations

from contexthub import store
from contexthub.extract import FileChange


def gh_pr(number, author="author-b", title="t", body="", merged="2026-10-29T00:00:00Z"):
    return {
        "number": number, "title": title, "body": body, "state": "closed", "merged_at": merged,
        "merge_commit_sha": "m" * 40, "user": {"login": author, "id": 7},
        "head": {"ref": "PROJ-1234", "sha": "h" * 40}, "base": {"ref": "main"},
    }


def ingest(number, **kw):
    rid = store.ensure_repo("github.com", 1, "example-org/airflow-dags")
    reverts = kw.pop("reverts", [])
    return store.upsert_pull(rid, gh_pr(number, **kw), [FileChange("dags/prd/P001_a.py", "modified")],
                             [("dag", "P001")], [("PROJ-1234", "title")], reverts)


def test_upsert_is_idempotent_and_redacts(database):
    a = ingest(1, body="token=abcd1234secret")
    b = ingest(1, body="token=abcd1234secret")
    assert a == b
    bundle = store.pull_bundle(a)
    assert "abcd1234secret" not in bundle["body"]
    assert bundle["assets"] == [{"asset_type": "dag", "asset_key": "P001"}]


def test_revert_link_only_to_known_prs(database):
    old = ingest(405)
    new = ingest(412, reverts=[405, 300])
    assert [r["number"] for r in store.pull_bundle(new)["reverts"]] == [405]
    assert [r["number"] for r in store.pull_bundle(old)["reverted_by"]] == [412]


def test_job_dedupe_and_recovery(database):
    sid = ingest(1)
    assert store.enqueue_job(sid, "draft", "draft:1:m") is not None
    assert store.enqueue_job(sid, "draft", "draft:1:m") is None
    job = store.claim_job()
    assert job and store.claim_job() is None
    assert store.recover_jobs() == 1
    assert store.claim_job()["id"] == job["id"]


def test_new_revision_supersedes_and_stale_button_is_rejected(database):
    sid = ingest(1)
    common = dict(markdown="m", question=None, quality="ok", refs=[], agent_model="x", inputs_digest="d")
    r1 = store.add_revision(sid, action="draft", **common)
    r2 = store.add_revision(sid, action="draft", **common)
    assert store.revision(r1)["status"] == "superseded"
    assert store.decide(r1, "approved", "U1") is False
    assert store.decide(r2, "approved", "U1") is True
    assert store.decide(r2, "rejected", "U1") is False
    assert store.pull_bundle(sid)["current"]["id"] == r2


def test_excerpts_only_from_pr_author_and_purged_on_decision(database):
    sid = ingest(7, author="Author-A")
    store.add_excerpt("example-org/airflow-dags", 7, "author-a", "s1", "왜냐하면 OOM", 7)
    store.add_excerpt("example-org/airflow-dags", 7, "author-b", "s2", "다른 사람 세션", 7)
    assert store.excerpts_for(sid) == ["왜냐하면 OOM"]
    rid = store.add_revision(sid, action="draft", markdown="m", question=None, quality="ok", refs=[],
                             agent_model="x", inputs_digest="d")
    store.decide(rid, "rejected", "U1")
    assert store.excerpts_for(sid) == []


REPO = "example-org/airflow-dags"
T0 = "2026-11-01T00:00:00Z"


def at(monkeypatch, days: float) -> None:
    """store 의 '지금' 을 T0 + days 로 둔다 (발췌 created_at·expires_at·만료 비교가 모두 store._now 를 쓴다)."""
    from datetime import datetime, timedelta

    t = datetime.strptime(T0, "%Y-%m-%dT%H:%M:%SZ") + timedelta(days=days)
    monkeypatch.setattr(store, "_now", lambda: t.strftime("%Y-%m-%dT%H:%M:%SZ"))


def iso(days: float) -> str:
    from datetime import datetime, timedelta

    return (datetime.strptime(T0, "%Y-%m-%dT%H:%M:%SZ") + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def excerpt_ids() -> list[int]:
    from contexthub import db

    return [r[0] for r in db.conn().execute("SELECT id FROM excerpts ORDER BY id")]


def test_unmerged_excerpt_kept_until_unmerged_cap(database, monkeypatch):
    """머지 전·머지 없이 닫힌 PR(수집 안 됨)은 받은 시각 + excerpt_unmerged_ttl_days(30) 까지 둔다 (D-53)."""
    at(monkeypatch, 0)
    eid = store.add_excerpt(REPO, 9, "author-a", "s1", "왜냐하면", 30)
    at(monkeypatch, 29.9)
    store.purge_excerpts()
    assert excerpt_ids() == [eid]
    at(monkeypatch, 30)
    store.purge_excerpts()
    assert excerpt_ids() == []


def test_excerpt_expires_ttl_after_merge_not_after_receipt(database, monkeypatch):
    """7일 넘게 열려 있다가 머지된 PR 도 머지 뒤 7일 동안 발췌를 쓴다 — 예전에는 받은 뒤 7일에 사라졌다 (D-53)."""
    at(monkeypatch, 0)
    store.add_excerpt(REPO, 7, "author-a", "s1", "왜냐하면 OOM", 30)
    at(monkeypatch, 20)
    sid = ingest(7, author="author-a", merged=iso(20))
    assert store.excerpts_for(sid) == ["왜냐하면 OOM"]
    at(monkeypatch, 26.9)
    store.purge_excerpts()
    assert store.excerpts_for(sid) == ["왜냐하면 OOM"]
    at(monkeypatch, 27)
    assert store.excerpts_for(sid) == []
    store.purge_excerpts()
    assert excerpt_ids() == []


def test_merged_rule_overrides_unmerged_cap(database, monkeypatch):
    """머지된 PR 은 저장된 expires_at(머지 전 상한, 기존 행은 받은 시각 + 7일)을 보지 않는다 —
    마이그레이션 없이 기존 운영 행도 머지 기준을 따른다."""
    from contexthub import db

    at(monkeypatch, 0)
    store.add_excerpt(REPO, 7, "author-a", "s1", "새 행", 30)
    store.add_excerpt(REPO, 7, "author-a", "s2", "기존 행", 30)
    db.conn().execute("UPDATE excerpts SET expires_at = ? WHERE session_ref = 's2'", (iso(7),))   # 0.14.0 이전 값
    sid = ingest(7, author="author-a", merged=iso(25))
    at(monkeypatch, 31)                                  # 머지 전 상한(30일)은 지났지만 머지 + 7일(32일) 전
    store.purge_excerpts()
    assert store.excerpts_for(sid) == ["새 행", "기존 행"]
    at(monkeypatch, 32)
    store.purge_excerpts()
    assert excerpt_ids() == []


def test_backfill_excerpt_counts_from_receipt(database, monkeypatch):
    """오래전 머지된 PR 에 머지 뒤 받은 발췌(세션 백필, D-40)는 받은 시각부터 7일 — 받자마자 만료되지 않는다."""
    at(monkeypatch, 0)
    sid = ingest(7, author="author-a", merged=iso(0))
    at(monkeypatch, 60)
    store.add_excerpt(REPO, 7, "author-a", "s1", "지난 세션", 30)
    store.purge_excerpts()
    assert store.excerpts_for(sid) == ["지난 세션"]
    at(monkeypatch, 67)
    assert store.excerpts_for(sid) == []
    store.purge_excerpts()
    assert excerpt_ids() == []


def test_unpublish_purges_excerpts_regardless_of_expiry(database):
    sid = ingest(7, author="author-a", merged=store._now())
    store.add_excerpt(REPO, 7, "author-a", "s1", "왜냐하면", 30)
    rid = store.add_revision(sid, action="draft", markdown="m", question=None, quality="ok", refs=[],
                             agent_model="x", inputs_digest="d", publish=True)
    assert store.excerpts_for(sid)
    assert store.unpublish(sid, rid, "author-a")
    assert excerpt_ids() == []


def test_search_finds_only_approved(database):
    sid = ingest(1, title="P001 offers JSON 적재 원복")
    rid = store.add_revision(sid, action="draft", markdown="## 왜\n과제 drop 으로 되돌림", question=None,
                             quality="ok", refs=[], agent_model="x", inputs_digest="d")
    assert store.search("과제 drop") == []
    store.decide(rid, "approved", "U1")
    assert [r["subject_id"] for r in store.search("과제 drop")] == [sid]
    assert [r["subject_id"] for r in store.search("P0")] == [sid]
    assert store.subjects_by_asset("P001") == [sid]
    assert store.subjects_by_work_item("PROJ-1234") == [sid]


def _publish(number, title, markdown):
    sid = ingest(number, title=title)
    store.add_revision(sid, action="draft", markdown=markdown, question=None, quality="ok", refs=[],
                       agent_model="x", inputs_digest="d", publish=True)
    return sid


def test_search_is_word_level_and_ranked(database):
    a = _publish(11, "P001 정산 수정", "## 왜\n정산 DAG에서 중복 집계가 생겨 dedup 로직 추가")
    b = _publish(12, "P002 테이블 변경", "## 왜\n정산 테이블 파티션 변경")
    c = _publish(13, "광고 지연", "## 왜\n광고 집계 지연 대응")
    rows = store.search("정산 중복 집계")                      # 구절 그대로는 어디에도 없다
    assert rows[0]["subject_id"] == a and rows[0]["matched"] == 3 and rows[0]["terms"] == 3
    assert {r["subject_id"] for r in rows[1:]} == {b, c}
    assert "[" in rows[0]["snippet"]
    # 구절이 그대로 있는 맥락이 같은 단어 수의 다른 맥락보다 앞선다
    d = _publish(14, "정산 보정", "## 왜\n중복 집계 정산 보정")
    e = _publish(15, "정산 보정 2", "## 왜\n정산 중복 집계 보정")
    assert store.search("정산 중복 집계")[0]["subject_id"] == e and d in [r["subject_id"] for r in store.search("정산 중복 집계")]
    assert store.search("dedup")[0]["subject_id"] == a          # 영문·3자 이상은 BM25 도 쓴다
    assert store.search("없는말 전혀") == []
    assert store.search("% _") == []                            # LIKE 와일드카드는 글자 그대로
    # 한 글자 단어는 빼고, 식별자 안의 . - 는 남긴다
    assert store.search_terms('왜 "P001" 을 a.b.c PROJ-1234 정산, 정산') == ["p001", "a.b.c", "proj-1234", "정산"]
    assert store.search_terms("왜") == ["왜"]


def test_list_filter_needs_all_words(database):
    a = _publish(21, "P001 정산", "## 왜\n정산 중복 집계")
    _publish(22, "P002", "## 왜\n정산 파티션")
    assert [r["subject_id"] for r in store.list_contexts(q="정산 중복")] == [a]


def test_bm25_prefers_rare_words_and_short_contexts(database):
    common = "## 왜\n" + "변경 적재 변경 적재 수정 " * 30          # 흔한 단어가 많이 든 긴 맥락
    a = _publish(31, "흔한 변경", common + "\n원복 은 없음")
    b = _publish(32, "짧은 원복", "## 왜\n키 원복")
    for i in range(33, 40):                                      # "변경" 은 흔하고 "원복" 은 드물다
        _publish(i, f"기타 {i}", "## 왜\n변경 적재")
    rows = store.search("변경 원복")
    assert rows[0]["subject_id"] == b                            # 드문 단어가 맞은 짧은 맥락이 먼저
    assert a in [r["subject_id"] for r in rows[:3]]
    assert rows[0]["score"] > rows[-1]["score"]
