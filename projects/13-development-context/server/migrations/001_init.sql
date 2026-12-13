-- ContextHub v2 스키마. docs/redesign/synthesis.md §3 골격 + trigger-hitl.md §6 + 2026-10-29/30 결정.
-- 공통 테이블(subjects·context_revisions·subject_links·assets)에는 PR 고유 필드를 두지 않는다
-- — 장기 확장(Incident·Operation …, synthesis.md §6)이 같은 테이블을 쓰기 때문이다.

CREATE TABLE repositories (
    id          INTEGER PRIMARY KEY,
    host        TEXT    NOT NULL,              -- github.com → Enterprise 전환 시 바뀐다 (enterprise-migration.md R1)
    external_id INTEGER NOT NULL,              -- GitHub repository id. 이름이 아니라 id 로 식별한다
    full_name   TEXT    NOT NULL,              -- owner/repo (표시용, 바뀔 수 있음)
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE (host, external_id)
);

CREATE TABLE subjects (
    id            INTEGER PRIMARY KEY,
    kind          TEXT    NOT NULL CHECK (kind IN ('pull_request')),
    repository_id INTEGER REFERENCES repositories(id),
    external_key  TEXT    NOT NULL,            -- PR 이면 번호
    title         TEXT    NOT NULL,
    state         TEXT    NOT NULL,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE (kind, repository_id, external_key)
);

CREATE TABLE pull_requests (
    subject_id    INTEGER PRIMARY KEY REFERENCES subjects(id) ON DELETE CASCADE,
    repository_id INTEGER NOT NULL REFERENCES repositories(id),
    number        INTEGER NOT NULL,
    author_login  TEXT    NOT NULL,
    author_id     INTEGER NOT NULL,            -- 로그인은 바뀔 수 있으므로 승인 권한 판정은 id 로 (교차 리뷰 #21)
    head_ref      TEXT    NOT NULL,
    base_ref      TEXT    NOT NULL,
    head_sha      TEXT    NOT NULL,
    merge_sha     TEXT,
    merged_at     TEXT,
    body          TEXT    NOT NULL DEFAULT '',
    UNIQUE (repository_id, number)
);

CREATE TABLE pr_files (
    subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    path       TEXT    NOT NULL,
    status     TEXT    NOT NULL,
    additions  INTEGER NOT NULL DEFAULT 0,
    deletions  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (subject_id, path)
);
CREATE INDEX pr_files_path ON pr_files(path);

-- 데이터 자산(DAG·BQ 테이블) — 유형 공통 연결축 (synthesis.md §6)
CREATE TABLE assets (
    subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    asset_type TEXT    NOT NULL,               -- dag | bq_table
    asset_key  TEXT    NOT NULL,
    PRIMARY KEY (subject_id, asset_type, asset_key)
);
CREATE INDEX assets_key ON assets(asset_type, asset_key);

CREATE TABLE work_items (
    id        INTEGER PRIMARY KEY,
    namespace TEXT NOT NULL,                   -- jira
    key       TEXT NOT NULL,                   -- TICKET
    UNIQUE (namespace, key)
);

-- 작업 키는 명시된 것만 연결한다. 추론 연결 없음 (2026-10-30 결정).
-- source=branch 는 브랜치명 재사용이 관측되어(pr-analysis §1) 약한 연결로 표시한다.
CREATE TABLE subject_work_items (
    subject_id   INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    work_item_id INTEGER NOT NULL REFERENCES work_items(id),
    source       TEXT    NOT NULL CHECK (source IN ('title', 'body', 'branch')),
    PRIMARY KEY (subject_id, work_item_id)
);

CREATE TABLE subject_links (
    source_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    relation  TEXT    NOT NULL CHECK (relation IN ('reverts')),
    PRIMARY KEY (source_id, target_id, relation)
);

-- status
--   proposed : 초안. 작성자 DM 에서 승인 대기
--   question : "왜" 근거가 없어 작성자에게 질문 중 (2026-10-29 결정)
--   approved / rejected : 작성자 결정
--   superseded : 같은 subject 의 더 새 revision 이 나와 무효 (오래된 버튼 차단, 교차 리뷰 #10)
CREATE TABLE context_revisions (
    id            INTEGER PRIMARY KEY,
    subject_id    INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    version       INTEGER NOT NULL,
    status        TEXT    NOT NULL CHECK (status IN ('proposed', 'question', 'approved', 'rejected', 'superseded')),
    action        TEXT    NOT NULL CHECK (action IN ('draft', 'ask_why', 'recommend_skip')),
    markdown      TEXT    NOT NULL,
    question      TEXT,
    quality       TEXT    NOT NULL CHECK (quality IN ('ok', 'missing')),
    refs_json     TEXT    NOT NULL DEFAULT '[]',
    agent_model   TEXT    NOT NULL,            -- 응답이 실제로 나온 모델 (fallback 포함, 교차 리뷰 #28)
    inputs_digest TEXT    NOT NULL,            -- 어떤 입력으로 만들었나. 발췌 원문은 저장하지 않는다
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    decided_by    TEXT,                        -- Slack user id
    decided_at    TEXT,
    decision_note TEXT,
    UNIQUE (subject_id, version)
);

CREATE TABLE subject_current (
    subject_id  INTEGER PRIMARY KEY REFERENCES subjects(id) ON DELETE CASCADE,
    revision_id INTEGER NOT NULL REFERENCES context_revisions(id)
);

-- 작성자가 DM 으로 준 이유·수정 의견. 다음 재작성의 입력이 된다
CREATE TABLE author_inputs (
    id          INTEGER PRIMARY KEY,
    subject_id  INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    revision_id INTEGER NOT NULL REFERENCES context_revisions(id),
    kind        TEXT    NOT NULL CHECK (kind IN ('answer', 'feedback')),
    text        TEXT    NOT NULL,
    slack_user  TEXT    NOT NULL,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

-- dedupe_key UNIQUE: 폴러가 같은 머지를 두 번 보거나 재시작해도 job 이 하나만 생긴다 (교차 리뷰 #9)
CREATE TABLE agent_jobs (
    id          INTEGER PRIMARY KEY,
    subject_id  INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    kind        TEXT    NOT NULL CHECK (kind IN ('draft', 'revise')),
    dedupe_key  TEXT    NOT NULL UNIQUE,
    state       TEXT    NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'done', 'failed')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX agent_jobs_state ON agent_jobs(state, id);

-- 세션 발췌. 비복제·임시 보관 (trigger-hitl.md §3, 교차 리뷰 #11).
-- PR 이 아직 수집되지 않았을 수 있으므로 (repo, number) 로 받는다.
CREATE TABLE excerpts (
    id            INTEGER PRIMARY KEY,
    repo_full     TEXT    NOT NULL,
    pr_number     INTEGER NOT NULL,
    github_login  TEXT    NOT NULL,            -- hook 사용자. PR 작성자와 다르면 쓰지 않는다 (교차 리뷰 #2)
    session_ref   TEXT    NOT NULL,
    text          TEXT    NOT NULL,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    expires_at    TEXT    NOT NULL
);
CREATE INDEX excerpts_pr ON excerpts(repo_full, pr_number);

CREATE TABLE people (
    github_login  TEXT PRIMARY KEY,
    slack_user_id TEXT NOT NULL UNIQUE
);

-- DM 게시 기록. 게시 후 재시작해도 중복 게시하지 않는다 (교차 리뷰 #9)
CREATE TABLE slack_messages (
    revision_id INTEGER PRIMARY KEY REFERENCES context_revisions(id) ON DELETE CASCADE,
    channel_id  TEXT NOT NULL,
    ts          TEXT NOT NULL
);

CREATE TABLE sync_cursors (
    repository_id INTEGER PRIMARY KEY REFERENCES repositories(id),
    merged_since  TEXT NOT NULL,               -- 이 시각 이후 머지된 PR 만 처리. 최초 기동 시각 (과거 PR 일괄 DM 방지)
    last_poll_at  TEXT
);

-- 승인된 current revision 만 색인한다. DB 에서 언제든 재구축 가능
CREATE VIRTUAL TABLE context_fts USING fts5(
    title, markdown, assets, work_items,
    subject_id UNINDEXED,
    tokenize = 'trigram'
);
