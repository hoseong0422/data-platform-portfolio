"""에이전트 루프: 도구 바인딩, 단독 맥락, 근거 검증, refusal. Claude API 는 가짜 클라이언트로 대신한다."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

from contexthub import agent
from contexthub.extract import FileChange


def bundle(work_items=()):
    return {
        "subject_id": 1, "full_name": "o/r", "number": 9, "author_login": "a", "title": "t", "head_ref": "b",
        "base_ref": "main", "merged_at": "2026-10-29", "body": "본문 token=abcd1234secret", "work_items": list(work_items),
        "reverts": [], "assets": [], "merge_sha": "m" * 40, "head_sha": "h" * 40,
    }


def job_input(**kw):
    return agent.JobInput(
        bundle=bundle(kw.pop("work_items", ())), files=[FileChange("dags/a.py", "modified", 1, 0, "+x")],
        commits=[{"sha": "abcdef1234567890", "message": "fix"}], excerpts=[], author_inputs=[],
        previous_markdown=None, related=[], **kw,
    )


OUT = {
    "action": "draft", "why_sources": ["pr_body"], "question": "", "skip_reason": "",
    "sections": dict.fromkeys(agent.OUTPUT_SCHEMA["properties"]["sections"]["required"], ""),
    "refs": ["dags/a.py", "abcdef1", "made/up.py"],
    "comment_results": [],
    "review_notes": [{"claim": "WI 는 임시 토큰을 쓴다", "verdict": "confirmed", "note": "GKE 메타데이터 서버가 단기 토큰 발급"}],
}


def resp(stop, content, model="claude-opus-5-5"):
    return NS(stop_reason=stop, content=content, model=model, stop_details=None, _request_id="r",
              usage=NS(input_tokens=1, output_tokens=1, cache_read_input_tokens=0))


class FakeClient:
    def __init__(self, responses):
        self.calls = []
        self._responses = iter(responses)
        self.beta = NS(messages=NS(create=self._create))

    async def _create(self, **kw):
        self.calls.append(kw)
        return next(self._responses)


async def test_tool_loop_then_structured_output():
    client = FakeClient([
        resp("tool_use", [NS(type="tool_use", id="t1", name="get_file_patch", input={"path": "dags/a.py"})]),
        resp("end_turn", [NS(type="text", text=json.dumps(OUT))], model="claude-opus-4-8"),
    ])
    d = await agent.draft(None, job_input(), client)
    assert d.refs == ["dags/a.py", "abcdef1"]          # 존재하지 않는 근거는 버린다
    assert d.model == "claude-opus-4-8"                 # 실제 응답 모델을 기록한다 (fallback)
    assert d.review_notes[0]["verdict"] == "confirmed"
    tool_result = client.calls[1]["messages"][-1]["content"][0]
    assert tool_result["content"] == "+x" and tool_result["is_error"] is False


async def test_tools_cannot_reach_other_files():
    text, err = await agent._run_tool(None, job_input(), "get_file_patch", {"path": "../other/secret.py"})
    assert err is True


def test_standalone_pr_gets_no_team_search_and_input_is_redacted():
    ji = job_input()
    assert ji.standalone
    assert "search_team_context" not in [t["name"] for t in agent._tools(ji.standalone)]
    assert "abcd1234secret" not in agent.build_prompt(ji)
    keyed = job_input(work_items=[{"key": "TICKET", "source": "title"}])
    assert "search_team_context" in [t["name"] for t in agent._tools(keyed.standalone)]
    branch_only = job_input(work_items=[{"key": "TICKET", "source": "branch"}])
    assert branch_only.standalone


async def test_refusal_raises():
    r = resp("refusal", [])
    r.stop_details = NS(category="cyber")
    with pytest.raises(agent.AgentError, match="refusal"):
        await agent.draft(None, job_input(), FakeClient([r]))


def test_echo_drops_pre_fallback_internal_blocks():
    blocks = [NS(type="thinking"), NS(type="text"), NS(type="fallback"), NS(type="tool_use")]
    assert [b.type for b in agent._echo(blocks)] == ["text", "fallback", "tool_use"]


def test_review_comments_go_into_prompt():
    ji = job_input()
    ji.review_comments = [{"id": 7, "line_no": 3, "quote": "- 키를 바꿈", "body": "WI 로 부르자", "author_email": "b@example.com"},
                          {"id": 8, "line_no": None, "quote": None, "body": "운영 주의 추가", "author_email": "a@example.com"}]
    p = agent.build_prompt(ji)
    assert '[7] (줄 "- 키를 바꿈") WI 로 부르자' in p and "[8] (본문 전체) 운영 주의 추가" in p
