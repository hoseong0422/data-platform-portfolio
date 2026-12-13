"""백필·자동 공개: DM 없이 바로 노출. 상태는 내용 기준(정리됨·근거 필요·사소함), 출처는 따로 (D-34)."""

from __future__ import annotations

from contexthub import store
from contexthub.rendering import render_for_reader
from test_store import ingest


def _backfill(sid, **kw):
    args = dict(action="draft", markdown="## 왜\n과제 drop 으로 되돌림", question=None, quality="ok", refs=[],
                agent_model="m", inputs_digest="d", origin="backfill")
    args.update(kw)
    return store.add_revision(sid, **args)


def test_backfill_is_visible_but_labeled_and_not_dmed(database):
    sid = ingest(1)
    rid = _backfill(sid)
    assert store.revision(rid)["status"] == "proposed"
    assert store.unposted_revisions() == []                      # DM 대상이 아니다
    out = render_for_reader(store.pull_bundle(sid))
    assert "출처: 에이전트가 PR 자료로 작성" in out and "작성자 미확인" not in out
    [hit] = store.search("과제 drop")
    assert hit["subject_id"] == sid and hit["state"] == "documented"


def test_backfill_ask_why_is_stored_with_question_for_later(database):
    sid = ingest(2)
    rid = _backfill(sid, action="ask_why", question="왜 되돌렸나요?", quality="missing")
    rev = store.revision(rid)
    assert rev["status"] == "question" and rev["question"] == "왜 되돌렸나요?"
    out = render_for_reader(store.pull_bundle(sid))
    assert "근거 필요" in out and "왜 되돌렸나요?" in out


def test_approval_does_not_change_state_only_content_does(database):
    # DM 시절 "이대로 저장" 으로 승인된 근거 없는 맥락(#447·#448)은 근거 필요로 보인다
    sid = ingest(3)
    rid = _backfill(sid, action="ask_why", question="왜?", quality="missing")
    assert store.decide(rid, "approved", "U1")
    assert store.state_of(store.revision(rid)) == "needs_why"
    assert store.list_contexts()[0]["state"] == "needs_why"


def test_rejecting_backfill_takes_it_down(database):
    sid = ingest(4)
    rid = _backfill(sid)
    assert store.decide(rid, "rejected", "U1")
    assert store.pull_bundle(sid)["current"] is None
    assert store.search("과제 drop") == []


def test_merge_origin_still_dms(database):
    sid = ingest(5)
    rid = store.add_revision(sid, action="draft", markdown="m", question=None, quality="ok", refs=[],
                             agent_model="m", inputs_digest="d")
    assert store.unposted_revisions() == [rid]
    assert store.pull_bundle(sid)["current"] is None             # 승인 전에는 노출하지 않는다


def test_auto_publish_on_merge_when_dm_disabled(database):
    sid = ingest(10)
    rid = store.add_revision(sid, action="ask_why", markdown="## 결정\nx", question="왜 바꿨나요?", quality="missing",
                             refs=[], agent_model="m", inputs_digest="d", publish=True)
    assert store.pull_bundle(sid)["current"]["id"] == rid
    assert store.unposted_revisions() == []                      # 공개된 것은 DM 대상이 아니다
    out = render_for_reader(store.pull_bundle(sid))
    assert "근거 필요" in out and "왜 바꿨나요?" in out


def test_trivial_and_author_edit_states(database):
    sid = ingest(30)
    rid = _backfill(sid, action="recommend_skip", question="리소스 수치 조정", quality="missing")
    assert store.state_of(store.revision(rid)) == "trivial"
    rid2 = store.add_revision(sid, action="draft", markdown="## 왜\n직접 씀", question=None, quality="ok", refs=[],
                              agent_model="author", inputs_digest="manual", publish=True, source="author",
                              edited_by="a@example.com")
    assert store.state_of(store.revision(rid2)) == "documented"
    assert "작성자가 직접 편집 (a@example.com" in render_for_reader(store.pull_bundle(sid))


def test_unpublish_works_even_for_approved(database):
    sid = ingest(31)
    rid = _backfill(sid)
    store.decide(rid, "approved", "U1")
    assert store.unpublish(sid, rid, "a@example.com")
    assert store.pull_bundle(sid)["current"] is None and store.search("과제 drop") == []
    assert not store.unpublish(sid, rid, "a@example.com")
