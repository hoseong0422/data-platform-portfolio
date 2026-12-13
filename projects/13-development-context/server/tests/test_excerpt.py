"""세션 발췌 allowlist — Orca 기계 텍스트 (D-54).

Orca 워커 브리프와 agent mail 은 태그 없는 평문 user 메시지라 태그 제거를 통과한다. 머리말·봉투만 지우고
코디네이터가 쓴 본문(사용자 결정이 워커 발췌에 들어가는 유일한 길)은 남기는지 본다.
픽스처는 로컬 transcript 의 형식만 옮긴 것이고 ID 는 가짜 값이다."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[2] / "client" / "hooks"

BRIEF_HEAD = """You are working inside Orca, a multi-agent IDE. You are a dispatched worker.
Your coordinator's Orca session ID is: orca_session_id:00000000-0000-0000-0000-000000000001
Your task ID is: task_000000000001
Your Orca session ID is: orca_session_id:00000000-0000-0000-0000-000000000002

The coordinator cannot see this chat. Reach it with the `orca orchestration` commands
below: ask, report a blocker, and finish with one worker_done.

=== CLI COMMANDS ===

```sh
  orca orchestration ask --from orca_session_id:00000000-0000-0000-0000-000000000002 --question "<your question>"
```

=== AFTER YOU SEND worker_done ===

worker_done ends your turn for this task: return to an idle prompt.

=== SUB-DISPATCH ===
If the task asks for helper workers, start them here.

---

"""
TASK_BODY = """# 작업: 파티션 키 변경

## 사용자 결정 (2026-12-01)
- 날짜 파티션을 일 단위로 바꾼다. 시간 단위는 스캔 비용 때문에 택하지 않았다.
- 본문에 `=== TASK ===` 표지를 인용해도 경계는 첫 표지다."""
BRIEF = BRIEF_HEAD + "=== TASK ===\n" + TASK_BODY

MAIL = """──── From: RUN:RUN_000000000003 (run:run_000000000003) (status) ────
Subject: Re: Question
diff 를 확인했고 승인합니다. 머지는 하지 마세요.
[결론] 일 단위 파티션으로 진행.
[Payload: {"taskId":"task_000000000001","dispatchId":"ctx_000000000004","outcome":"succeeded"}]
[Reply: orca orchestration reply --id msg_000000000005 --body "..."]
[To give this worker more work: orca orchestration send --to dispatch:ctx_000000000004 --subject "..." --body "..."]
────────────────────────────────────────────────────────────

[Agent mail. Status never wakes: reply to its message (orca orchestration reply --id <msg>).]"""
MAIL_KEPT = "Subject: Re: Question\ndiff 를 확인했고 승인합니다. 머지는 하지 마세요.\n[결론] 일 단위 파티션으로 진행."

HUMAN = "어제 You are working inside Orca, a multi-agent IDE. 라는 문구가 발췌에 남았는데 이유가 뭐야?"
ANSWER = "You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n로 시작하는 브리프 때문입니다."


@pytest.fixture()
def ex():
    spec = importlib.util.spec_from_file_location("_excerpt_under_test", HOOKS / "_excerpt.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write(tmp_path, *messages):
    f = tmp_path / "s.jsonl"
    f.write_text("\n".join(json.dumps({"type": role, "timestamp": "2026-12-01T00:00:00Z", "gitBranch": "feat-x",
                                       "cwd": "/w/airflow-dags",
                                       "message": {"role": role, "content": [{"type": "text", "text": text}]}})
                           for role, text in messages) + "\n")
    return f


def test_brief_keeps_task_body_only(ex):
    out = ex._clean(BRIEF, "user")
    assert out == TASK_BODY
    for machine in ("orca_session_id", "task_000000000001", "orca orchestration", "=== CLI COMMANDS ==="):
        assert machine not in out


def test_brief_without_task_marker_is_dropped(ex):
    assert ex._clean(BRIEF_HEAD + "본문처럼 보이는 줄", "user") == ""


def test_mail_envelope_stripped_subject_and_body_kept(ex):
    assert ex._clean(MAIL, "user") == MAIL_KEPT
    question = ("──── From: DISPATCH:CTX_000000000006 (dispatch:ctx_000000000006) (question) ────\n"
                "Subject: Question\n커밋해도 될까요?\n"
                '[Payload: {"taskId":"task_000000000001","question":"커밋해도 될까요?"}]\n'
                '[Reply: orca orchestration reply --id msg_000000000007 --body "..."]\n' + "─" * 60)
    assert ex._clean(question, "user") == "Subject: Question\n커밋해도 될까요?"


@pytest.mark.parametrize("text", [
    "Name this chat from the user's first request.\nWrite a short, specific title of at most 48 characters.\n\n"
    "First request:\n파티션 바꿔줘\n\nThis is a naming-only task. Do not edit files, run commands, use tools, "
    "or perform the first request.",
    "Orca restarted. Resume the original unfinished user task with existing commitments and authorization.",
    "Orca restarted, which stopped what you were doing: a reply in progress. Then carry on.",
    "You have 1 orchestration message. Run `orca orchestration check --run run_000000000008`.",
    "You have 2 orchestration messages. Run `orca orchestration check`.",
])
def test_orca_notices_dropped_whole(ex, text):
    assert ex._clean(text, "user") == ""


@pytest.mark.parametrize("text", [
    HUMAN,
    "  " + BRIEF,                                                   # 첫 줄 완전 일치가 아니면 건드리지 않는다
    "참고로 ──── From: 같은 줄을 직접 쳤다",
    "You have 1 orchestration message. Run `orca orchestration check`. 그런데 이건 왜 왔어?",
    "Orca restarted 됐는데 하던 일 이어서 해줘",
])
def test_human_text_untouched(ex, text):
    assert ex._strip_orca(text) == text


def test_extract_and_records_apply_same_rules(ex, tmp_path):
    f = _write(tmp_path, ("user", BRIEF), ("assistant", ANSWER), ("user", MAIL), ("user", HUMAN),
               ("user", "You have 1 orchestration message. Run `orca orchestration check`."))
    expected = [("user", TASK_BODY), ("assistant", ANSWER), ("user", MAIL_KEPT), ("user", HUMAN)]
    got, _ = ex.extract(f)
    assert got == expected
    recs, lines = ex.records(f)
    assert [(r["role"], r["text"]) for r in recs] == expected
    assert [r["line"] for r in recs] == [0, 1, 2, 3] and len(lines) == 5
