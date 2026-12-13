-- 작성자 입력 속 기술 주장의 확인 결과 (confirmed / corrected / unverified).
-- 맥락 본문(markdown)에는 넣지 않고 승인 DM 에만 보여준다 — 작성자가 고쳐진 표현을 보고 승인하게 하기 위해서다.
ALTER TABLE context_revisions ADD COLUMN review_notes_json TEXT NOT NULL DEFAULT '[]';
