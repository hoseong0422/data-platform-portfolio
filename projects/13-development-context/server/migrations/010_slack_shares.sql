-- 공유 스레드 합치기 (0.12.0, design.md D-50)
--
-- 다른 채널의 수집된 스레드를 링크로 공유한 스레드는 따로 요약하지 않고 원래 스레드에 합친다.
-- shared_into: 합쳐진 원래 스레드 id. 이 행은 목록·검색·MCP 에서 숨기고, 원래 스레드 상세에 "공유된 곳" 으로만 보인다.
-- 공유하며 덧붙인 메시지는 원래 스레드를 요약할 때 입력으로 함께 쓴다(원문은 여전히 저장하지 않는다).
ALTER TABLE slack_threads ADD COLUMN shared_into INTEGER REFERENCES slack_threads(id) ON DELETE CASCADE;
CREATE INDEX slack_threads_shared_into ON slack_threads(shared_into);
