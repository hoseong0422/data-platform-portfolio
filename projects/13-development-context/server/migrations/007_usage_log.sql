-- 조회 기록 (0.8.1, design.md D-42) — 검색이 실제로 실패하는 비율을 재서 벡터 검색 도입 시점을 정한다 (D-38·D-39)
--
-- 누가 찾았는지(회사 이메일)를 함께 남긴다 — 같은 사람이 곧바로 다른 말로 다시 찾았는지(재검색)를 세려면 필요하다
-- (사용자 결정, 2026-11-03). 검색어는 redact 후 저장하고, settings.usage_retention_days 가 지나면 지운다.
-- 포트포워드(127.0.0.1) 조회처럼 토큰이 없는 호출은 user_email 이 NULL 이다.
CREATE TABLE usage_log (
    id           INTEGER PRIMARY KEY,
    at           TEXT    NOT NULL,
    source       TEXT    NOT NULL CHECK (source IN ('mcp', 'ui')),
    tool         TEXT    NOT NULL,              -- context_search · context_get_pr · … / ui_list
    query        TEXT    NOT NULL,              -- 검색어 또는 조회 키(PR·자산·Jira 키)
    user_email   TEXT,
    result_count INTEGER NOT NULL,
    result_ids   TEXT    NOT NULL DEFAULT '[]', -- 상위 subject id (최대 10개)
    duration_ms  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX usage_log_at ON usage_log(at);
CREATE INDEX usage_log_user ON usage_log(user_email, at);
