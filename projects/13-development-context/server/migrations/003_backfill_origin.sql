-- 백필 (synthesis.md §5, 2026-10-30 B안).
-- 기동 전에 머지된 PR 을 DM 없이 초안으로 채운다. 작성자가 확인하지 않았으므로 status 는 proposed 로 두고
-- subject_current 로 바로 노출하되, 조회 시 "작성자 미확인" 라벨을 붙인다.
-- status 를 proposed 로 남겨 두는 이유: 나중에 선택적으로 DM 확인(승인·수정)을 붙일 때 기존 전이를 그대로 쓴다.
ALTER TABLE context_revisions ADD COLUMN origin TEXT NOT NULL DEFAULT 'merge' CHECK (origin IN ('merge', 'backfill'));
ALTER TABLE agent_jobs ADD COLUMN origin TEXT NOT NULL DEFAULT 'merge' CHECK (origin IN ('merge', 'backfill'));
