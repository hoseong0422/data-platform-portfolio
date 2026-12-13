"""REST — hook·세션 백필 전용. 세션 발췌를 받는다 (trigger-hitl.md §3, D-40).

hook 은 도메인(`https://contexthub.data.prd.example.com/v1/...`)으로 보내고 Google ID 토큰으로 인증한다 (D-31).
port-forward(127.0.0.1)로 들어온 요청은 로컬 개발·운영 점검용으로 토큰 없이 받는다.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from . import auth, store
from .config import settings

router = APIRouter(prefix="/v1")

_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")


class ExcerptIn(BaseModel):
    repo: str = Field(pattern=_REPO.pattern)
    pr_number: int = Field(gt=0)
    github_login: str = Field(min_length=1, max_length=100)
    session_ref: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=200_000)
    # 이미 머지·공개된 PR 에 과거 세션 발췌를 붙이는 백필 (client/backfill_sessions.py, D-40)
    backfill: bool = False


def _requester(request: Request, authorization: str | None) -> str | None:
    """발췌 주인의 GitHub 로그인. 토큰이 있으면 토큰에서, port-forward 요청이면 None(본문 값 사용)."""
    if authorization and authorization.lower().startswith("bearer "):
        try:
            return auth.verify(authorization.split(" ", 1)[1].strip()).github_login
        except auth.AuthError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
    host = request.client.host if request.client else ""
    if host in ("127.0.0.1", "::1"):
        return None
    raise HTTPException(status_code=401, detail="Authorization: Bearer <Google ID 토큰> 이 필요하다")


@router.post("/excerpts", status_code=202)
def post_excerpt(
    body: ExcerptIn, request: Request, authorization: str | None = Header(default=None)
) -> dict[str, object]:
    """PR 작성자와 발췌 주인이 같은지는 초안 작성 시점에 확인한다 (store.excerpts_for).
    여기서 거르지 않는 이유: PR 이 아직 수집되기 전(머지 전)에 들어오기 때문이다.
    동기 함수라 FastAPI 가 스레드에서 돌린다 — 토큰 검증의 공개키 조회가 이벤트 루프를 막지 않는다."""
    login = _requester(request, authorization) or body.github_login
    if body.repo not in settings.repos:
        return {"accepted": False, "reason": "대상 레포가 아님"}
    if body.backfill:
        return _backfill_excerpt(body, login)
    eid = store.add_excerpt(body.repo, body.pr_number, login, body.session_ref, body.text,
                            settings.excerpt_unmerged_ttl_days)
    return {"accepted": True, "id": eid}


def _backfill_excerpt(body: ExcerptIn, login: str) -> dict[str, object]:
    """머지된 PR 에 과거 세션 발췌를 붙여 다시 쓴다 — **본인 PR 이고 지금 "근거 필요" 일 때만** (D-40).
    정리됨·사소함은 이미 읽히는 맥락이라 건드리지 않는다. 한 PR 의 세션은 클라이언트가 한 번에 묶어 보낸다
    (job 이 먼저 돌면 뒤에 온 발췌를 못 쓰므로). 다시 쓴 뒤 발췌는 지운다 (pipeline.run_job)."""
    sid = store.subject_of_pr(body.repo, body.pr_number)
    if sid is None:
        return {"accepted": False, "reason": "수집되지 않은 PR"}
    b = store.pull_bundle(sid)
    if b["author_login"].lower() != login.lower():
        return {"accepted": False, "reason": "본인 PR 이 아님"}
    cur = b["current"]
    if not cur or store.state_of(cur) != "needs_why":
        return {"accepted": False, "reason": "근거 필요 상태가 아님"}
    eid = store.add_excerpt(body.repo, body.pr_number, login, body.session_ref, body.text,
                            settings.excerpt_unmerged_ttl_days)
    queued = store.enqueue_job(sid, "revise", f"session:{cur['id']}", origin=cur["origin"]) is not None
    return {"accepted": True, "id": eid, "queued": queued}


@router.get("/my-contexts")
def my_contexts(request: Request, state: str | None = None,
                authorization: str | None = Header(default=None)) -> dict[str, object]:
    """토큰 주인의 노출 중인 맥락 목록 (세션 백필이 찾을 PR). port-forward 로는 주인을 알 수 없어 토큰이 필요하다."""
    login = _requester(request, authorization)
    if not login:
        raise HTTPException(status_code=401, detail="Authorization: Bearer <Google ID 토큰> 이 필요하다")
    return {"github_login": login, "contexts": store.my_contexts(login, state)}


@router.get("/whoami")
def whoami(request: Request, authorization: str | None = Header(default=None)) -> dict[str, object]:
    """설치 점검용 — 토큰이 통과하고 어떤 GitHub 로그인으로 매핑되는지 돌려준다."""
    login = _requester(request, authorization)
    return {"github_login": login, "repos": settings.repos}
