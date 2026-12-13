-- PR 생성 시각 (0.15.0, design.md D-55)
--
-- GitHub PR 응답의 created_at(PR 을 연 시각)을 저장한다. 수집(`store.upsert_pull`)이 채우고, 이 컬럼 전에 수집한 PR 은
-- `cli backfill-pr-times` 로 GitHub 에서 다시 읽어 채운다. 채우기 전에는 NULL 이고, 조회 응답은 생성 시각을 생략한다.
-- 이름을 created_at 이 아니라 opened_at 으로 둔 이유: pull_requests 와 조인하는 excerpts, context_revisions, agent_jobs 에
-- 모두 created_at(행을 만든 시각)이 있어, 같은 이름이면 조인 쿼리에서 뜻이 섞이고 한정자 없는 컬럼이 모호해진다.
ALTER TABLE pull_requests ADD COLUMN opened_at TEXT;
