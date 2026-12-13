-- UI 수정 이력 (0.4.0, design.md D-33).
-- source: 누가 본문을 썼나 — agent(에이전트 초안·재작성) / author(작성자가 UI 에서 직접 편집)
-- edited_by: UI 에서 이 revision 을 만든 사람의 회사 이메일 (Google 로그인). 에이전트 초안이면 NULL
ALTER TABLE context_revisions ADD COLUMN source TEXT NOT NULL DEFAULT 'agent' CHECK (source IN ('agent', 'author'));
ALTER TABLE context_revisions ADD COLUMN edited_by TEXT;
