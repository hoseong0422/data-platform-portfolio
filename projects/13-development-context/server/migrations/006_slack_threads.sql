-- Slack 스레드 수집 미리보기 (0.8.0, design.md D-41)
--
-- 봇이 초대된 공개 채널에서 수집 대상자(settings.slack_collect_logins)가 참여한 스레드를 하루 한 번 요약한다.
-- 실험 단계라 맥락(subjects)과 섞지 않는다 — 검색(context_fts)·MCP·전체 맥락 목록에 나오지 않고,
-- 수집 대상자만 /ui/slack 에서 본다. 채택 규칙(이모지·키워드 등)을 정한 뒤 subject 로 옮길지 결정한다.
--
-- 원문 메시지는 저장하지 않는다. 요약 문장마다 근거 메시지 ts 를 남기고 링크로 원문을 연다.
CREATE TABLE slack_threads (
    id                INTEGER PRIMARY KEY,
    channel_id        TEXT    NOT NULL,
    channel_name      TEXT    NOT NULL,
    thread_ts         TEXT    NOT NULL,
    permalink         TEXT    NOT NULL,
    started_at        TEXT    NOT NULL,            -- 스레드 첫 메시지 시각 (UTC ISO)
    last_reply_ts     TEXT    NOT NULL,            -- 요약에 넣은 마지막 메시지 ts. 이후 답글이 생기면 다시 요약한다
    message_count     INTEGER NOT NULL,
    participants_json TEXT    NOT NULL,            -- 참여한 수집 대상자의 github_login (그 외 참여자는 남기지 않는다)
    kind              TEXT    NOT NULL CHECK (kind IN ('decision', 'caution', 'open_question', 'none')),
    status            TEXT    NOT NULL CHECK (status IN ('decided', 'proposed', 'reversed', 'open', 'none')),
    title             TEXT    NOT NULL,
    points_json       TEXT    NOT NULL,            -- [{"text": ..., "ts": [근거 메시지 ts...]}]
    pr_urls_json      TEXT    NOT NULL DEFAULT '[]',
    jira_keys_json    TEXT    NOT NULL DEFAULT '[]',
    assets_json       TEXT    NOT NULL DEFAULT '[]',
    model             TEXT    NOT NULL,
    inputs_digest     TEXT    NOT NULL,
    review            TEXT    NOT NULL DEFAULT 'pending' CHECK (review IN ('pending', 'adopted', 'dropped')),
    reviewed_by       TEXT,
    reviewed_at       TEXT,
    collected_at      TEXT    NOT NULL,            -- 처음 수집한 시각
    updated_at        TEXT    NOT NULL,            -- 마지막으로 요약한 시각
    UNIQUE (channel_id, thread_ts)
);
CREATE INDEX slack_threads_updated ON slack_threads(updated_at);

-- 수집 실행 기록 — 매일 돌았는지, 몇 건을 봤는지 미리보기 화면에서 확인한다
CREATE TABLE slack_collect_runs (
    id           INTEGER PRIMARY KEY,
    started_at   TEXT    NOT NULL,
    finished_at  TEXT,
    channels     INTEGER NOT NULL DEFAULT 0,
    threads_seen INTEGER NOT NULL DEFAULT 0,
    summarized   INTEGER NOT NULL DEFAULT 0,
    error        TEXT
);
