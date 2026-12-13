#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""PostToolUse[Bash] — `gh pr create` 로 PR 이 만들어지면 그 PR 구간의 세션 발췌를 서버로 보낸다.

수집기일 뿐이다. Claude 에게 아무것도 주입하지 않는다 (trigger-hitl.md §1).
- 사용자 루트 설정(~/.claude/settings.json)에 설치된다 (D-32). 설치가 곧 개인 opt-in 이다.
- 대상 레포(config.json 의 repos)의 PR 일 때만 보낸다 — 다른 레포의 대화는 밖으로 나가지 않는다.
- 명령이 `gh pr create` 일 때만 동작한다. stdout 에 PR URL 이 있다는 것만으로는 동료 PR 을 본 경우와
  구분되지 않는다 (교차 리뷰 P1 #2, spike-results.md S2).
- 도메인으로 보내고 Google ID 토큰으로 인증한다 (D-31). 발췌의 주인은 서버가 토큰으로 정한다.
- "이번 PR 구간" = 같은 세션에서 직전에 보낸 줄 다음부터 지금까지. 서버가 202 를 준 뒤에만 offset 을 옮긴다
  (교차 리뷰 #7). 실패하면 그 발췌는 잃는다 — best-effort (교차 리뷰 #12 결정).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _common as c  # noqa: E402
from _excerpt import extract  # noqa: E402
from _redaction import redact_text  # noqa: E402

MAX_CHARS = 150_000


def main() -> None:
    data = c.read_hook_input()
    command = str((data.get("tool_input") or {}).get("command", ""))
    if data.get("tool_name") != "Bash" or not re.search(r"\bgh\s+pr\s+create\b", command) or c.paused():
        return
    cfg = c.config()
    resp = data.get("tool_response") or {}
    stdout = resp.get("stdout", "") if isinstance(resp, dict) else str(resp)
    m = re.search(rf"https://{re.escape(cfg['github_host'])}/([\w.-]+/[\w.-]+)/pull/(\d+)", stdout)
    transcript = data.get("transcript_path")
    if not m or not transcript:
        return
    repo = m.group(1)
    if repo not in cfg["repos"]:
        c.debug(f"{repo} 는 대상 레포가 아니라 보내지 않음")
        return
    token = c.identity_token()
    if not token:
        c.debug("gcloud 로그인이 필요하다 (gcloud auth login)")
        return

    session = data.get("session_id") or "unknown"
    offset_file = c.state_path(f"excerpt-offset-{re.sub(r'[^A-Za-z0-9_-]', '', session)}")
    start = int(offset_file.read_text()) if offset_file.exists() else 0
    msgs, end = extract(transcript, start)
    if not msgs:
        return
    text = "\n\n".join(f"[{role}] {t}" for role, t in msgs)
    text = (redact_text(text) or "")[-MAX_CHARS:]
    status = c.post_json(cfg["api"], "/v1/excerpts", {
        # github_login 은 형식상 보낸다 — 서버는 토큰의 이메일로 주인을 정한다
        "repo": repo, "pr_number": int(m.group(2)), "github_login": "via-token",
        "session_ref": session, "text": text,
    }, token)
    c.debug(f"excerpt {repo}#{m.group(2)} {len(text)} chars → {status}")
    if status == 202:
        offset_file.write_text(str(end))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 — hook 은 절대 실패로 끝나지 않는다
        c.bail(exc)
    sys.exit(0)
