-- 결정 변경 연결 (0.9.0, design.md D-45) — "이 PR 이 앞선 PR 의 결정을 바꿨다"
--
-- 되돌림(subject_links.relation='reverts')은 제목·본문의 되돌림 표기로 서버가 결정적으로 정한다. 바뀜은 그보다 약한 관계
-- (결정 일부를 바꿈)라 에이전트가 새 PR 을 쓸 때 앞선 맥락과 비교해 판정하고, 무엇이 바뀌었는지 한 줄(what)을 함께 남긴다.
-- subject_links 는 CHECK(relation IN ('reverts')) 에 위치 기반 INSERT 를 쓰고 있어 넓히지 않고 표를 따로 둔다.
-- 같은 PR 을 다시 쓰면(revise) 그 PR 이 낸 연결을 통째로 바꾼다.
CREATE TABLE context_changes (
    source_id  INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,   -- 바꾼 PR (나중)
    target_id  INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,   -- 바뀐 PR (앞)
    what       TEXT    NOT NULL,                                             -- 무엇이 어떻게 바뀌었나 한 줄
    model      TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    PRIMARY KEY (source_id, target_id)
);
CREATE INDEX context_changes_target ON context_changes(target_id);
