"""맥락 UI — 목록·상세·수정 (0.4.0, design.md D-33).

- Google 로그인(`example.com` 계정)만 들어온다. 누가 무엇을 바꿨는지는 회사 이메일로 남는다.
- 본문 줄마다 **누구나** 리뷰 코멘트를 달고, **PR 작성자**가 모아 제출하면 에이전트가 한 번에 반영한다 (D-35).
  작성자 판정: 로그인 이메일 → GitHub 로그인(settings.github_logins) 이 PR 작성자와 같을 때.
  본문을 사람이 직접 고치는 경로는 없다 — 모든 수정이 공식 용어·기술 주장 확인을 거친다.
- 홈은 "내 맥락": 내 PR 중 근거 필요를 위에. DM 을 없앤 대신 여기서 보강을 유도한다 (synthesis.md §5).
- 상태는 내용 기준 — 정리됨·근거 필요·사소함 (D-34). 누가 썼는지는 출처로 따로 보인다.
- 화면은 서버에서 그린 HTML 몇 장이다. 본문 마크다운은 원시 HTML 을 이스케이프해 렌더한다(PR 본문이 섞인다).
- 폼은 세션에 묶인 CSRF 토큰을 확인한다 (쿠키 SameSite=Lax 와 이중 방어).
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt

from . import pipeline, store, usage
from .config import settings
from .rendering import commentable_lines, later_notice, pr_url, provenance

router = APIRouter()
log = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9))
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
_md = MarkdownIt("commonmark", {"html": False}).enable("table")
templates.env.filters["markdown"] = lambda text: _md.render(text or "")

STATES = {
    "documented": ("정리됨", "ok"),
    "needs_why": ("근거 필요", "warn"),
    "trivial": ("사소함", "muted"),
}
templates.env.globals["STATES"] = STATES
COMMENT_STATES = {
    "pending": ("제출 대기", "info"), "submitted": ("반영 중", "info"), "applied": ("반영됨", "ok"),
    "partial": ("일부 반영", "warn"), "declined": ("반영 안 함", "muted"), "dismissed": ("닫힘", "muted"),
    "outdated": ("이전 버전", "muted"),
}
templates.env.globals["COMMENT_STATES"] = COMMENT_STATES
templates.env.globals["COMMENT_MAX_CHARS"] = store.COMMENT_MAX_CHARS
templates.env.globals["REVIEW_MAX_COMMENTS"] = store.REVIEW_MAX_COMMENTS

oauth = OAuth()
if settings.ui_enabled:
    oauth.register(
        name="google",
        client_id=settings.google_oauth_client_id,
        client_secret=settings.google_oauth_client_secret,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )


# ------------------------------------------------------------------ 세션
def _user(request: Request) -> dict[str, Any] | None:
    return request.session.get("user")


def _login_redirect(request: Request) -> RedirectResponse:
    nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/auth/login?next={quote(nxt)}", status_code=303)


def _expected_csrf(request: Request) -> str:
    return request.session.get("csrf", "")


def _check_csrf(request: Request, token: str) -> None:
    if not token or not secrets.compare_digest(token, _expected_csrf(request)):
        raise HTTPException(status_code=403, detail="CSRF 토큰이 맞지 않는다 — 페이지를 새로고침하고 다시 시도")


def _slack_viewer(user: dict[str, Any] | None) -> bool:
    """Slack 수집 미리보기는 수집 대상자 본인들만 본다 (D-41) — 다른 사람 발언이 섞인 요약이라 아직 팀에 열지 않는다."""
    login = (user or {}).get("github_login") or ""
    return settings.slack_collect_enabled and login.lower() in {k.lower() for k in settings.slack_targets}


def _render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    user = _user(request)
    return templates.TemplateResponse(request, name, {"user": user, "csrf": _expected_csrf(request),
                                                      "slack_viewer": _slack_viewer(user), **ctx})


@router.get("/auth/login", include_in_schema=False)
async def login(request: Request, next: str = "/ui"):
    if not settings.ui_enabled:
        raise HTTPException(status_code=503, detail="UI 로그인이 설정되지 않았다 (GOOGLE_OAUTH_* · CONTEXTHUB_SESSION_SECRET)")
    request.session["next"] = next if next.startswith("/ui") else "/ui"   # 열린 리디렉션 방지
    return await oauth.google.authorize_redirect(
        request, settings.public_url.rstrip("/") + "/auth/callback", hd=settings.allowed_domain, prompt="select_account")


@router.get("/auth/callback", include_in_schema=False)
async def callback(request: Request):
    try:
        token = await oauth.google.authorize_access_token(request)
    except OAuthError as exc:
        raise HTTPException(status_code=400, detail=f"로그인 실패: {exc.error}") from exc
    info = token.get("userinfo") or {}
    # hd 파라미터는 계정 선택 화면 힌트일 뿐이라 ID 토큰의 hd 를 다시 확인한다
    if info.get("hd") != settings.allowed_domain or not info.get("email_verified"):
        raise HTTPException(status_code=403, detail=f"{settings.allowed_domain} 계정만 로그인할 수 있다")
    email = str(info["email"]).lower()
    logins = {k.lower(): v for k, v in settings.github_logins.items()}
    request.session["user"] = {"email": email, "name": info.get("name") or email, "github_login": logins.get(email)}
    request.session["csrf"] = secrets.token_urlsafe(32)
    return RedirectResponse(request.session.pop("next", "/ui"), status_code=303)


@router.get("/auth/logout", include_in_schema=False)
async def logout(request: Request):
    request.session.clear()
    return HTMLResponse("<p>로그아웃했습니다. <a href='/ui'>다시 로그인</a></p>")


# ------------------------------------------------------------------ 화면
@router.get("/ui", include_in_schema=False)
async def home(request: Request):
    if not (u := _user(request)):
        return _login_redirect(request)
    t0 = time.monotonic()
    mine = store.list_contexts(author=u["github_login"]) if u["github_login"] else []
    usage.record("ui", "ui_home", "", [r["subject_id"] for r in mine], t0, user_email=u["email"])
    return _render(request, "home.html",
                   needs_why=[r for r in mine if r["state"] == "needs_why"],
                   recent=[r for r in mine if r["state"] != "needs_why"][:20],
                   counts=store.state_counts())


@router.get("/ui/contexts", include_in_schema=False)
async def contexts(request: Request, repo: str = "", author: str = "", state: str = "", asset: str = "",
                   work_item: str = "", q: str = ""):
    if not _user(request):
        return _login_redirect(request)
    filters = {"repo": repo, "author": author, "state": state, "asset": asset, "work_item": work_item, "q": q}
    t0 = time.monotonic()
    rows = store.list_contexts(**{k: v or None for k, v in filters.items()})
    # 검색(q·자산·작업 키)은 ui_list, 그 밖의 넘겨보기는 ui_browse — 검색 실패율(D-42)에 넘겨보기가 섞이지 않게
    tool = "ui_list" if (q or asset or work_item) else "ui_browse"
    usage.record("ui", tool, " ".join(f"{k}={v}" for k, v in filters.items() if v),
                 [r["subject_id"] for r in rows], t0, user_email=_user(request)["email"])
    return _render(request, "list.html", rows=rows, filters=filters, facets=store.facets(),
                   qs=urlencode({k: v for k, v in filters.items() if v}))


def _detail_ctx(request: Request, sid: int) -> dict[str, Any]:
    try:
        b = store.pull_bundle(sid)
    except store.NotFound as exc:
        raise HTTPException(status_code=404, detail="없는 맥락") from exc
    u = _user(request) or {}
    cur = b["current"]
    all_comments = store.comments(sid)
    current = [c for c in all_comments if cur and c["revision_id"] == cur["id"]]
    md = cur["markdown"] if cur else ""
    ok = commentable_lines(md)
    return {
        "lines": [(i, line, i in ok) for i, line in enumerate(md.split("\n")) if line.strip()],
        "by_line": {i: [c for c in current if c["line_no"] == i] for i in {c["line_no"] for c in current}},
        "pending": [c for c in current if c["status"] == "pending"],
        "past": [c for c in all_comments if c not in current],
        "me": u.get("email"),
        "b": b, "cur": cur, "state": store.state_of(cur) if cur else None, "url": pr_url(b),
        "source": provenance(b) if cur else None,
        "is_owner": bool(u.get("github_login")) and u["github_login"].lower() == b["author_login"].lower(),
        "notes": json.loads(cur.get("review_notes_json") or "[]") if cur else [],
        "history": store.revisions(sid), "busy": store.open_jobs(sid), "later": later_notice(b),
    }


@router.get("/ui/contexts/{sid}", include_in_schema=False)
async def detail(request: Request, sid: int, msg: str = ""):
    if not (u := _user(request)):
        return _login_redirect(request)
    t0 = time.monotonic()
    ctx = _detail_ctx(request, sid)
    if not msg:     # 코멘트·보강 뒤 되돌아온 화면(msg 있음)은 같은 사람의 같은 조회라 다시 세지 않는다
        b = ctx["b"]
        usage.record("ui", "ui_detail", f"{b['full_name']}#{b['number']}", [sid], t0, user_email=u["email"])
    return _render(request, "detail.html", msg=msg, **ctx)


def _owner_action(request: Request, sid: int, csrf: str) -> dict[str, Any]:
    if not _user(request):
        raise HTTPException(status_code=401, detail="로그인이 필요하다")
    _check_csrf(request, csrf)
    ctx = _detail_ctx(request, sid)
    if not ctx["is_owner"]:
        raise HTTPException(status_code=403, detail="본인 PR 의 맥락만 수정할 수 있다")
    if not ctx["cur"]:
        raise HTTPException(status_code=409, detail="노출 중인 맥락이 없다")
    return ctx


def _back(sid: int, msg: str) -> RedirectResponse:
    return RedirectResponse(f"/ui/contexts/{sid}?msg={quote(msg)}", status_code=303)


@router.post("/ui/contexts/{sid}/reason", include_in_schema=False)
async def reason(request: Request, sid: int, csrf: str = Form(""), text: str = Form(...)):
    """이유·보탤 내용을 받아 에이전트가 다시 쓴다. 대화체는 다듬고 기술 주장은 확인한다 (D-24·D-25)."""
    ctx = _owner_action(request, sid, csrf)
    if not text.strip():
        return _back(sid, "내용을 입력해 주세요")
    cur = ctx["cur"]
    kind = "answer" if cur["action"] == "ask_why" else "feedback"
    iid = store.add_author_input(cur["id"], kind, text.strip(), _user(request)["email"])
    store.enqueue_job(sid, "revise", f"revise:{cur['id']}:{iid}", origin=cur["origin"])
    return _back(sid, "에이전트가 반영해 다시 쓰고 있습니다. 1분쯤 뒤 새로고침하세요 (근거가 채워지면 정리됨으로 바뀝니다)")


@router.post("/ui/contexts/{sid}/refresh-body", include_in_schema=False)
async def refresh_body(request: Request, sid: int, csrf: str = Form("")):
    """머지 뒤 고친 PR 제목·본문을 다시 읽어 맥락을 다시 쓴다 (D-52). 작성자만 — 다시 쓰는 비용이 들고, 고친 사람도 작성자다."""
    _owner_action(request, sid, csrf)
    try:
        changed = await pipeline.refresh_body(request.app.state.gh, sid)
    except Exception:  # noqa: BLE001 — GitHub 장애·권한 문제는 화면에 알리고 끝낸다
        log.exception("refresh body failed for subject %s", sid)
        return _back(sid, "GitHub 에서 PR 을 읽지 못했습니다. 잠시 뒤 다시 시도해 주세요")
    if not changed:
        return _back(sid, "PR 제목·본문이 지금 맥락을 쓸 때와 같습니다. 다시 쓰지 않았습니다")
    return _back(sid, "바뀐 PR 본문을 읽었습니다. 에이전트가 새 본문으로 다시 쓰고 있습니다. 1분쯤 뒤 새로고침하세요")


@router.post("/ui/contexts/{sid}/comments", include_in_schema=False)
async def add_comment(request: Request, sid: int, csrf: str = Form(""), revision_id: int = Form(...),
                      line_no: str = Form(""), body: str = Form(...)):
    """누구나 단다. 제출(반영)은 PR 작성자만 한다."""
    if not (u := _user(request)):
        raise HTTPException(status_code=401, detail="로그인이 필요하다")
    _check_csrf(request, csrf)
    ctx = _detail_ctx(request, sid)
    if not ctx["cur"] or revision_id != ctx["cur"]["id"]:
        return _back(sid, "본문이 새 버전으로 바뀌었습니다. 화면을 다시 확인하고 코멘트해 주세요")
    body = body.strip()
    if not body:
        return _back(sid, "코멘트 내용을 입력해 주세요")
    if len(body) > store.COMMENT_MAX_CHARS:
        return _back(sid, f"코멘트는 {store.COMMENT_MAX_CHARS}자까지입니다 ({len(body)}자)")
    lines = ctx["cur"]["markdown"].split("\n")
    n = int(line_no) if line_no.strip().isdigit() else None
    if n is not None and n not in commentable_lines(ctx["cur"]["markdown"]):
        return _back(sid, "코멘트는 본문 줄에만 달 수 있습니다 (제목·PR 정보·섹션 이름 제외)")
    store.add_comment(sid, revision_id, n, lines[n] if n is not None else None, body, u["email"])
    who = "제출하면" if ctx["is_owner"] else f"작성자({ctx['b']['author_login']})가 제출하면"
    return _back(sid, f"코멘트를 달았습니다. {who} 에이전트가 반영합니다")


@router.post("/ui/contexts/{sid}/comments/{cid}/dismiss", include_in_schema=False)
async def dismiss_comment(request: Request, sid: int, cid: int, csrf: str = Form("")):
    """제출 전 코멘트를 닫는다 — 코멘트 작성자 본인 또는 PR 작성자."""
    if not (u := _user(request)):
        raise HTTPException(status_code=401, detail="로그인이 필요하다")
    _check_csrf(request, csrf)
    c = store.comment(cid)
    if not c or c["subject_id"] != sid:
        raise HTTPException(status_code=404, detail="없는 코멘트")
    if c["author_email"] != u["email"] and not _detail_ctx(request, sid)["is_owner"]:
        raise HTTPException(status_code=403, detail="코멘트 작성자나 PR 작성자만 닫을 수 있다")
    store.close_comment(cid, "dismissed")
    return _back(sid, "코멘트를 닫았습니다")


@router.post("/ui/contexts/{sid}/review", include_in_schema=False)
async def submit_review(request: Request, sid: int, csrf: str = Form("")):
    """PR 작성자가 대기 중인 코멘트를 모아 제출한다 — 에이전트 호출 한 번에 함께 반영."""
    ctx = _owner_action(request, sid, csrf)
    key, n, rest = store.submit_review(sid, ctx["cur"]["id"])
    if not key:
        return _back(sid, "제출할 코멘트가 없습니다")
    more = f" 남은 {rest}개는 반영된 뒤 다시 제출해 주세요 (한 번에 {store.REVIEW_MAX_COMMENTS}개)." if rest else ""
    return _back(sid, f"코멘트 {n}개를 제출했습니다. 1분쯤 뒤 새로고침하면 반영 결과가 보입니다.{more}")


@router.post("/ui/contexts/{sid}/hide", include_in_schema=False)
async def hide(request: Request, sid: int, csrf: str = Form(""), revision_id: int = Form(...)):
    ctx = _owner_action(request, sid, csrf)
    if revision_id != ctx["cur"]["id"] or not store.unpublish(sid, revision_id, _user(request)["email"]):
        return _back(sid, "이미 처리됐거나 새 버전이 있습니다. 화면을 다시 확인해 주세요")
    return _back(sid, "공개를 내렸습니다 (검색·MCP 에서 제외)")


# ------------------------------------------------------------------ Slack 수집 미리보기 (D-41)
SLACK_KINDS = {"decision": ("결정", "ok"), "caution": ("운영 주의", "warn"), "open_question": ("논의 중", "info"),
               "none": ("남길 것 없음", "muted")}
SLACK_STATUS = {"decided": "확정", "proposed": "제안", "reversed": "번복", "open": "결론 없음", "none": ""}
SLACK_REVIEW = {"pending": ("검토 대기", "info"), "adopted": ("채택", "ok"), "dropped": ("버림", "muted")}
_BACKGROUND: set[Any] = set()


def _slack_guard(request: Request) -> dict[str, Any]:
    u = _user(request)
    if not _slack_viewer(u):
        raise HTTPException(status_code=404, detail="없는 페이지")
    return u  # type: ignore[return-value]


@router.get("/ui/slack", include_in_schema=False)
async def slack_threads(request: Request, review: str = "", all: str = "", msg: str = ""):
    if not _user(request):
        return _login_redirect(request)
    _slack_guard(request)
    store.purge_dropped_slack_threads(settings.slack_trash_days)   # 하루 한 번 수집을 기다리지 않고 화면을 열 때도 비운다
    trash = review == "dropped"
    rows = store.list_slack_threads(review=review, include_none=bool(all) or trash)
    for r in rows:
        r["last_at"] = datetime.fromtimestamp(float(r["last_reply_ts"]), KST).strftime("%Y-%m-%d %H:%M")
        r["preview"] = r["summary"] or "\n".join(f"- {p['text']}" for p in r["points"][:3])
        if trash and r["reviewed_at"]:
            left = datetime.strptime(r["reviewed_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC) \
                + timedelta(days=settings.slack_trash_days) - datetime.now(UTC)
            r["days_left"] = max(0, left.days + (1 if left.seconds else 0))
    return _render(request, "slack.html", rows=rows, trash=trash, trash_days=settings.slack_trash_days, counts=store.slack_counts(), runs=store.last_slack_runs(),
                   review=review, show_all=bool(all), msg=msg, KINDS=SLACK_KINDS, STATUS=SLACK_STATUS,
                   REVIEW=SLACK_REVIEW, hour=settings.slack_collect_hour_kst,
                   lookback=settings.slack_collect_lookback_days)


@router.get("/ui/slack/{tid}", include_in_schema=False)
async def slack_thread_detail(request: Request, tid: int):
    if not _user(request):
        return _login_redirect(request)
    _slack_guard(request)
    from .slack_collect import message_link

    r = store.slack_thread(tid)
    if not r:
        raise HTTPException(status_code=404, detail="없는 스레드 (휴지통에서 지워졌을 수 있다)")
    if r.get("shared_into"):                       # 공유 스레드는 합쳐진 원래 스레드로 (D-50)
        return RedirectResponse(f"/ui/slack/{r['shared_into']}", status_code=303)
    base = r["permalink"].split("/archives/")[0]
    r["shares"] = [{**s, "url": f"{base}/archives/{s['channel_id']}/p{s['thread_ts'].replace('.', '')}"}
                   for s in store.slack_shares(tid)]
    r["links"] = [[message_link(r["permalink"], r["channel_id"], r["thread_ts"], ts) for ts in p["ts"]]
                  for p in r["points"]]
    return _render(request, "slack_detail.html", r=r, KINDS=SLACK_KINDS, STATUS=SLACK_STATUS, REVIEW=SLACK_REVIEW,
                   trash_days=settings.slack_trash_days)


@router.post("/ui/slack/{tid}/review", include_in_schema=False)
async def slack_review(request: Request, tid: int, csrf: str = Form(""), review: str = Form(...),
                       back: str = Form("/ui/slack")):
    u = _slack_guard(request)
    _check_csrf(request, csrf)
    if review not in store.SLACK_REVIEWS or not store.review_slack_thread(tid, review, u["email"]):
        raise HTTPException(status_code=400, detail="잘못된 요청")
    return RedirectResponse(back if back.startswith("/ui/slack") else "/ui/slack", status_code=303)


@router.post("/ui/slack/collect", include_in_schema=False)
async def slack_collect_now(request: Request, csrf: str = Form("")):
    """하루 한 번을 기다리지 않고 지금 수집한다. 이미 돌고 있으면 그대로 둔다."""
    _slack_guard(request)
    _check_csrf(request, csrf)
    import asyncio

    from . import slack_collect

    if slack_collect._lock.locked():
        msg = "이미 수집 중입니다. 잠시 뒤 새로고침하세요"
    else:
        task = asyncio.get_running_loop().create_task(slack_collect.collect_once())
        _BACKGROUND.add(task)                       # 참조를 잡아 두지 않으면 끝나기 전에 GC 될 수 있다
        task.add_done_callback(_BACKGROUND.discard)
        msg = "수집을 시작했습니다. 스레드 수에 따라 몇 분 걸립니다 — 잠시 뒤 새로고침하세요"
    return RedirectResponse(f"/ui/slack?msg={quote(msg)}", status_code=303)
