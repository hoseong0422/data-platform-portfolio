-- 맥락 본문 줄 단위 리뷰 코멘트 (0.5.0, design.md D-35).
-- 누구나 달고(pending), PR 작성자가 모아 제출하면(submitted) 에이전트가 한 번에 반영해 새 버전을 쓴다.
-- 에이전트가 코멘트마다 결과를 돌려준다: applied / partial / declined (+ result_note).
-- dismissed: 작성자가 반영하지 않기로 함 / outdated: 제출 전에 본문이 새 버전으로 바뀜
CREATE TABLE context_comments (
    id           INTEGER PRIMARY KEY,
    subject_id   INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    revision_id  INTEGER NOT NULL REFERENCES context_revisions(id),
    line_no      INTEGER,               -- 본문 줄 번호(0부터). NULL 이면 본문 전체에 대한 코멘트
    quote        TEXT,                  -- 코멘트를 단 줄의 원문 — 버전이 바뀌어도 무엇에 단 코멘트인지 남는다
    body         TEXT    NOT NULL,
    author_email TEXT    NOT NULL,
    status       TEXT    NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'submitted', 'applied', 'partial', 'declined', 'dismissed', 'outdated')),
    result_note  TEXT,
    review_key   TEXT,                  -- 같은 제출 묶음 (revise job 의 dedupe_key)
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX context_comments_subject ON context_comments(subject_id, status);
