-- Slack 스레드 목록 요약·링크 메시지 (0.10.0, design.md D-46)
--
-- summary: 목록에 보이는 3줄 요약(불릿). points 는 상세 화면에서 전체로 보인다.
-- linked_json: 스레드 메시지에 걸린 Slack 메시지 링크 가운데 요약 입력에 넣은 것 [{channel_id, ts, url, ok}].
--   ok=false 는 봇이 읽지 못한 링크(초대되지 않은 채널·비공개 채널·DM)다. 원문은 저장하지 않는다(D-41).
ALTER TABLE slack_threads ADD COLUMN summary TEXT NOT NULL DEFAULT '';
ALTER TABLE slack_threads ADD COLUMN linked_json TEXT NOT NULL DEFAULT '[]';

-- 휴지통 (D-47): 버린 스레드는 목록에서 빠지고 휴지통에 보관했다가 settings.slack_trash_days(7일) 뒤 지운다.
-- 지운 스레드가 다음 수집에서 되살아나지 않게 마지막 답글 ts 만 남긴다 — 그 뒤 새 답글이 달리면 새 논의로 보고 다시 수집한다.
CREATE TABLE slack_thread_tombstones (
    channel_id    TEXT NOT NULL,
    thread_ts     TEXT NOT NULL,
    last_reply_ts TEXT NOT NULL,
    purged_at     TEXT NOT NULL,
    PRIMARY KEY (channel_id, thread_ts)
);
