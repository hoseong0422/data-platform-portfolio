"""수집(폴러) → 에이전트 job → revision 저장 → DM.

트리거는 **머지**다 (synthesis.md §5, 2026-10-29). 셀프 머지가 0분이라 PR 생성 시점에 초안을 만들 이유가 없다.
머지된 PR 은 크기와 상관없이 전부 작성자 DM 으로 간다.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from . import agent, store
from .config import settings
from .extract import PullData, assets, revert_targets, work_item_keys
from .github import GitHub
from .redaction import redact_text
from .rendering import render_context

log = logging.getLogger(__name__)

Notifier = Callable[[int], Awaitable[None]]
REFRESH_PREFIX = "refresh:"     # PR 본문 다시 읽기로 건 revise job (D-52)


def draft_key(full_name: str, number: int, merge_sha: str | None) -> str:
    return f"draft:{full_name}#{number}:{merge_sha}"


async def _save_pull(gh: GitHub, full_name: str, pr: dict[str, Any]) -> int:
    """PR 응답을 저장하고 자산·작업 키·되돌림을 지금 규칙으로 뽑는다."""
    number = pr["number"]
    repo_id = store.ensure_repo(settings.github_host, pr["base"]["repo"]["id"], full_name)
    files = await gh.pull_files(full_name, number)
    data = PullData(number, pr["title"], pr.get("body") or "", pr["head"]["ref"], files)
    return store.upsert_pull(
        repo_id, pr, files, assets(data, settings.asset_kinds(full_name)),
        work_item_keys(data, settings.jira_projects), revert_targets(data),
    )


async def ingest_pull(gh: GitHub, full_name: str, number: int, *, enqueue: bool = True) -> int:
    pr = await gh.pull(full_name, number)
    sid = await _save_pull(gh, full_name, pr)
    if enqueue and pr.get("merged_at"):
        store.enqueue_job(sid, "draft", draft_key(full_name, number, pr.get("merge_commit_sha")))
    return sid


def refresh_key(revision_id: int, title: str, body: str) -> str:
    """같은 버전·같은 본문으로는 한 번만 다시 쓴다. 버전을 넣어 두면 A→B→A 로 되돌린 본문도 다시 반영된다."""
    digest = hashlib.sha256(f"{title}\0{body}".encode()).hexdigest()[:16]
    return f"{REFRESH_PREFIX}{revision_id}:{digest}"


async def refresh_body(gh: GitHub, subject_id: int) -> bool:
    """머지 뒤 고친 PR 제목·본문을 다시 읽는다 (D-52). 바뀌었으면 저장을 갱신하고 revise job 을 건다.

    에이전트는 저장된 본문(pull_bundle)을 읽으므로 "본문 바뀌었으니 다시 봐줘" 라는 입력만으로는 새 본문을 볼 수 없다.
    비교는 저장할 때와 같은 redact 를 거친 값끼리 한다 — 가려진 secret 만 바뀐 경우까지 에이전트를 돌릴 이유는 없다.
    GitHub 에는 GET 만 한다 (불변조건 6). 바뀌지 않았으면 False — 에이전트(비용)를 부르지 않는다."""
    b = store.pull_bundle(subject_id)
    cur = b["current"]
    if not cur:
        raise store.NotFound(f"subject {subject_id} has no current revision")
    pr = await gh.pull(b["full_name"], b["number"])
    title, body = redact_text(pr["title"]) or "", redact_text(pr.get("body") or "") or ""
    if (title, body) == (b["title"] or "", b["body"] or ""):
        return False
    await _save_pull(gh, b["full_name"], pr)
    store.reindex(subject_id)       # 본문에서 뽑는 작업 키·자산이 바뀌었을 수 있다. 새 버전이 나오기 전에도 검색이 맞게
    store.enqueue_job(subject_id, "revise", refresh_key(cur["id"], title, body), origin=cur["origin"])
    return True


async def poll_once(gh: GitHub) -> int:
    """커서(최초 기동 시각) 이후 머지된 PR 을 수집한다. 새로 큐에 넣은 수를 돌려준다."""
    queued = 0
    for full_name in settings.repos:
        meta = await gh.repo(full_name)
        repo_id = store.ensure_repo(settings.github_host, meta["id"], full_name)
        cur = store.cursor(repo_id)
        since = cur["merged_since"]
        # updated 내림차순으로 훑되, 직전 폴링 10분 전까지만 본다. 처음이면 기준 시각까지
        stop_at = cur["last_poll_at"] or since
        page = 1
        while page <= 5:
            pulls = await gh.closed_pulls(full_name, page)
            for p in pulls:
                if (p.get("merged_at") and p["merged_at"] >= since
                        and settings.collects_author(full_name, (p.get("user") or {}).get("login"))):
                    if not store.has_job(draft_key(full_name, p["number"], p.get("merge_commit_sha"))):
                        await ingest_pull(gh, full_name, p["number"])
                        queued += 1
            if len(pulls) < 50 or pulls[-1]["updated_at"] < _minus_minutes(stop_at, 10):
                break
            page += 1
        store.set_cursor(repo_id)
    return queued


def _minus_minutes(iso: str, minutes: int) -> str:
    from datetime import datetime, timedelta

    t = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ") - timedelta(minutes=minutes)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


async def run_job(gh: GitHub, job: dict[str, Any]) -> int:
    ji = await agent.gather(gh, job["subject_id"])
    ji.body_refreshed = str(job.get("dedupe_key", "")).startswith(REFRESH_PREFIX)
    d = await agent.draft(gh, ji)
    quality = "ok" if d.action != "ask_why" and d.why_sources else "missing"
    markdown = render_context(ji.bundle, d.sections, d.refs)
    rid = store.add_revision(
        job["subject_id"], action=d.action, markdown=markdown,
        question=d.question if d.action == "ask_why" else (d.skip_reason or None),
        quality=quality, refs=d.refs, agent_model=d.model, inputs_digest=d.inputs_digest,
        review_notes=d.review_notes, origin=job.get("origin", "merge"), publish=not settings.dm_enabled,
    )
    store.set_changes(job["subject_id"], d.changes, d.model)     # 앞선 PR 의 결정을 바꿨나 (D-45)
    if ji.review_comments:
        store.apply_comment_results(d.comment_results, [c["id"] for c in ji.review_comments])
    if str(job.get("dedupe_key", "")).startswith("session:"):
        store.purge_excerpts(job["subject_id"])     # 세션 백필 발췌는 다시 쓴 뒤 지운다 (불변조건 5, D-40)
    log.info("revision %s (%s, %s) for subject %s usage=%s", rid, d.action, quality, job["subject_id"], d.usage)
    return rid


async def poll_loop(gh: GitHub) -> None:
    while True:
        try:
            n = await poll_once(gh)
            if n:
                log.info("poll: %s PR queued", n)
            store.purge_excerpts()
        except Exception:  # noqa: BLE001 — 폴러는 죽지 않는다. 다음 주기에 다시 본다
            log.exception("poll failed")
        await asyncio.sleep(settings.poll_interval_sec)


async def post_pending(notify: Notifier) -> None:
    """DM 이 아직 안 나간 revision 을 보낸다. 실패해도 job 을 다시 돌리지 않는다 —
    에이전트를 재실행하면 비용이 들고 같은 PR 에 초안이 또 생긴다."""
    for rid in store.unposted_revisions():
        try:
            await notify(rid)
        except Exception:  # noqa: BLE001
            log.exception("notify revision %s failed — 다음 주기에 다시 보낸다", rid)


async def job_loop(gh: GitHub, notify: Notifier) -> None:
    store.recover_jobs()
    idle = 0
    while True:
        job = store.claim_job()
        if not job:
            idle += 1
            if idle % 20 == 1:
                await post_pending(notify)
            await asyncio.sleep(3)
            continue
        try:
            await run_job(gh, job)
            store.finish_job(job["id"])
        except Exception as exc:  # noqa: BLE001
            log.exception("job %s failed", job["id"])
            store.fail_job(job["id"], repr(exc))
            await asyncio.sleep(10)
        await post_pending(notify)
