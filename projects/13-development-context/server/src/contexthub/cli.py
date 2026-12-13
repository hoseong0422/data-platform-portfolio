"""운영·검증용 명령. `uv run python -m contexthub.cli draft example-org/airflow-dags 422`"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging

from . import agent, db, pipeline, store
from .config import settings
from .github import GitHub
from .rendering import insert_summary, kst, summary_of


async def _draft(repo: str, number: int) -> None:
    gh = GitHub()
    try:
        sid = await pipeline.ingest_pull(gh, repo, number, enqueue=False)
        store.enqueue_job(sid, "draft", f"manual:{repo}#{number}:{store.latest_markdown(sid) is not None}")
        job = store.claim_job()
        assert job
        rid = await pipeline.run_job(gh, job)
        store.finish_job(job["id"])
        rev = store.revision(rid)
        print(f"--- revision {rid} action={rev['action']} quality={rev['quality']} model={rev['agent_model']}")
        if rev["question"]:
            print(f"question/skip: {rev['question']}")
        print(rev["markdown"])
    finally:
        await gh.aclose()


async def _backfill(repo: str, limit: int, dry_run: bool) -> None:
    """도입 전 머지 PR 을 DM 없이 초안으로 채운다 (synthesis.md §5 B안, D-27).

    수집만 여기서 하고 초안 작성은 서버의 job worker 가 순서대로 처리한다 — 파드 안에서
    `kubectl exec` 로 실행하는 것을 전제로 한다. 되돌림 연결이 대상 PR 을 찾을 수 있게
    머지가 오래된 것부터 수집한 뒤 큐에 넣는다.
    """
    gh = GitHub()
    try:
        meta = await gh.repo(repo)
        rid = store.ensure_repo(settings.github_host, meta["id"], repo)
        since = store.cursor(rid)["merged_since"]   # 이 시각 이후 머지는 폴러가 DM 경로로 처리한다
        seen: dict[int, dict] = {}
        for page in range(1, 6):
            pulls = await gh.closed_pulls(repo, page)
            for p in pulls:
                if (p.get("merged_at") and p["merged_at"] < since
                        and settings.collects_author(repo, (p.get("user") or {}).get("login"))):
                    seen[p["number"]] = p
            if len(pulls) < 50:
                break
        picked = sorted(seen.values(), key=lambda p: p["merged_at"], reverse=True)[:limit]
        todo = [p for p in reversed(picked)
                if not store.has_job(pipeline.draft_key(repo, p["number"], p.get("merge_commit_sha")))]
        print(f"대상 {len(picked)}건 (머지 {picked[-1]['merged_at'][:10] if picked else '-'} ~ "
              f"{picked[0]['merged_at'][:10] if picked else '-'}), 새로 처리 {len(todo)}건")
        if dry_run:
            for p in todo:
                print(f"  #{p['number']} {p['merged_at'][:10]} {p['user']['login']} {p['title'][:60]}")
            return
        sids = [(await pipeline.ingest_pull(gh, repo, p["number"], enqueue=False), p) for p in todo]
        for sid, p in sids:
            store.enqueue_job(sid, "draft", pipeline.draft_key(repo, p["number"], p.get("merge_commit_sha")),
                              origin="backfill")
        print(f"큐에 {len(sids)}건 넣음 — 서버 job worker 가 처리한다 (DM 없음)")
    finally:
        await gh.aclose()


async def _backfill_pr_times(repo: str | None, limit: int, dry_run: bool, gh: GitHub | None = None) -> None:
    """0.15.0 전에 수집한 PR 의 생성 시각(GitHub created_at)을 채운다 (D-55). 맥락 본문과 에이전트는 건드리지 않는다.

    PR 마다 GitHub 에서 GET 한 번(불변조건 6: 쓰기 없음). 이미 채워진 PR 은 대상이 아니라 몇 번 돌려도 같다.
    dry-run 도 GitHub 에서 읽어 채울 값을 보여 주고, 저장만 하지 않는다.
    """
    own = gh is None
    gh = gh or GitHub()
    try:
        todo = store.pulls_without_opened_at(repo)
        print(f"생성 시각이 빈 PR {len(todo)}건" + (f", 이번에 {min(limit, len(todo))}건 처리" if limit < len(todo) else ""))
        done = failed = 0
        for p in todo[:limit]:
            try:
                opened = (await gh.pull(p["full_name"], p["number"])).get("created_at")
            except Exception as exc:  # noqa: BLE001 (한 건 실패로 나머지를 멈추지 않는다. 다시 돌리면 남은 것만 한다)
                print(f"  {p['full_name']}#{p['number']}: GitHub 조회 실패 ({exc})")
                failed += 1
                continue
            if not opened:
                print(f"  {p['full_name']}#{p['number']}: created_at 없음")
                failed += 1
                continue
            print(f"  {p['full_name']}#{p['number']} 생성 {kst(opened)} (머지 {kst(p['merged_at'])})")
            if not dry_run and store.set_opened_at(p["subject_id"], opened):
                done += 1
        print(f"{done}건 저장, 실패 {failed}건" + (" (dry-run, 저장 안 함)" if dry_run else ""))
    finally:
        if own:
            await gh.aclose()


async def _reextract(repo: str) -> None:
    """수집된 PR 의 자산·작업 키·되돌림을 현재 규칙으로 다시 뽑는다 (D-30). 맥락 본문과 에이전트는 건드리지 않는다."""
    gh = GitHub()
    try:
        rows = store.db.conn().execute(
            """SELECT p.number FROM pull_requests p JOIN repositories r ON r.id = p.repository_id
               WHERE r.full_name = ? ORDER BY p.merged_at""", (repo,)).fetchall()
        for (n,) in rows:
            sid = await pipeline.ingest_pull(gh, repo, n, enqueue=False)
            got = ", ".join(f"{a['asset_type']}:{a['asset_key']}" for a in store.pull_bundle(sid)["assets"]) or "-"
            print(f"#{n} {got}")
            store.reindex(sid)
        print(f"{len(rows)}건 다시 추출")
    finally:
        await gh.aclose()


async def _summarize(limit: int, dry_run: bool) -> None:
    """0.9.0 이전에 만든 맥락에 맨 위 요약을 붙인다. 본문 나머지는 그대로 두고 새 버전으로 공개한다.

    에이전트를 다시 돌려 전체를 새로 쓰지 않는다 — 세션 발췌는 이미 지워져 같은 본문을 다시 만들 수 없다
    (불변조건 5). 상태·출처(action·quality·source·origin)는 지금 버전을 그대로 잇는다.
    """
    rows = store.db.conn().execute(
        """SELECT r.* FROM subject_current sc JOIN context_revisions r ON r.id = sc.revision_id
           JOIN pull_requests p ON p.subject_id = sc.subject_id ORDER BY p.merged_at DESC""").fetchall()
    todo = [dict(r) for r in rows if not summary_of(r["markdown"])][:limit]
    print(f"요약 없는 맥락 {len(todo)}건 처리 예정")
    done = 0
    for cur in todo:
        sid = cur["subject_id"]
        if store.open_jobs(sid):
            print(f"  subject {sid}: 진행 중인 job 이 있어 건너뜀")
            continue
        summary, model = await agent.summarize(cur["markdown"])
        print(f"  subject {sid} v{cur['version']}\n{summary}")
        if dry_run:
            continue
        md = insert_summary(cur["markdown"], summary)
        store.add_revision(
            sid, action=cur["action"], markdown=md, question=cur["question"], quality=cur["quality"],
            refs=json.loads(cur["refs_json"]), agent_model=model,
            inputs_digest="summary:" + hashlib.sha256(cur["markdown"].encode()).hexdigest()[:16],
            review_notes=json.loads(cur["review_notes_json"] or "[]"), origin=cur["origin"], publish=True,
            source=cur["source"], edited_by=cur["edited_by"],
        )
        done += 1
    print(f"{done}건 새 버전으로 공개" + (" (dry-run — 저장 안 함)" if dry_run else ""))


async def _detect_changes(limit: int, dry_run: bool) -> None:
    """0.9.0 이전 맥락끼리 바뀜(앞선 PR 의 결정을 바꿈)을 판정해 연결한다 (D-45). 본문은 건드리지 않는다.

    머지 오래된 순으로, 같은 작업 키·자산을 다룬 앞선 맥락이 있는 PR 만 판정한다. 다시 돌리면 그 PR 의 연결을 새로 판정한다.
    """
    rows = store.db.conn().execute(
        """SELECT sc.subject_id, r.markdown, g.full_name, p.number FROM subject_current sc
           JOIN context_revisions r ON r.id = sc.revision_id JOIN pull_requests p ON p.subject_id = sc.subject_id
           JOIN repositories g ON g.id = p.repository_id ORDER BY p.merged_at""").fetchall()
    todo = [(dict(r), pr) for r in rows if (pr := store.prior_contexts(r["subject_id"]))][:limit]
    print(f"앞선 맥락이 있는 PR {len(todo)}건 판정")
    linked = 0
    for r, priors in todo:
        changes, model = await agent.judge_changes(r["markdown"], priors)
        names = {p["subject_id"]: agent.prior_key(p) for p in priors}
        for tid, what in changes:
            print(f"  {r['full_name']}#{r['number']} → {names[tid]}: {what}")
        if not dry_run:
            store.set_changes(r["subject_id"], changes, model)
        linked += len(changes)
    print(f"바뀜 {linked}건" + (" (dry-run — 저장 안 함)" if dry_run else " 저장"))



async def _slack_resummarize(limit: int, include_none: bool) -> None:
    """저장된 Slack 스레드를 지금 규칙(3줄 요약·링크 메시지, 0.10.0)으로 다시 요약한다. 검토 상태는 유지한다 (D-46)."""
    from . import slack_collect

    stats = await slack_collect.resummarize_all(limit=limit, include_none=include_none)
    print("이미 수집 중이라 건너뜀" if stats is None else f"다시 요약: {stats}")



async def _slack_merge_shares(dry_run: bool) -> None:
    """0.12.0 전에 따로 요약된 공유 스레드를 원래 스레드에 합친다 (D-50)."""
    from . import slack_collect

    stats = await slack_collect.merge_existing_shares(dry_run=dry_run)
    print("이미 수집 중이라 건너뜀" if stats is None else f"합친 공유 스레드: {stats}" + (" (dry-run)" if dry_run else ""))


def main() -> None:
    logging.basicConfig(level=settings.log_level)
    p = argparse.ArgumentParser(prog="contexthub")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("draft", help="PR 하나를 수집해 초안을 만든다 (DM 은 보내지 않는다)")
    d.add_argument("repo")
    d.add_argument("number", type=int)
    b = sub.add_parser("backfill", help="도입 전 머지 PR 을 DM 없이 맥락으로 채운다")
    b.add_argument("repo")
    b.add_argument("--limit", type=int, default=50)
    b.add_argument("--dry-run", action="store_true", help="대상 목록만 보여준다")
    t = sub.add_parser("backfill-pr-times", help="0.15.0 전에 수집한 PR 의 생성 시각을 GitHub 에서 채운다")
    t.add_argument("--repo", help="owner/name. 없으면 수집된 모든 레포")
    t.add_argument("--limit", type=int, default=1000)
    t.add_argument("--dry-run", action="store_true", help="채울 값만 보여 주고 저장하지 않는다")
    r = sub.add_parser("reextract", help="수집된 PR 의 자산 등을 현재 규칙으로 다시 뽑는다 (본문 유지)")
    r.add_argument("repo")
    s = sub.add_parser("summarize", help="요약이 없는 기존 맥락에 맨 위 요약을 붙인다 (0.9.0)")
    s.add_argument("--limit", type=int, default=500)
    s.add_argument("--dry-run", action="store_true", help="요약만 보여 주고 저장하지 않는다")
    c = sub.add_parser("detect-changes", help="기존 맥락끼리 결정 변경(바뀜)을 판정해 연결한다 (0.9.0)")
    c.add_argument("--limit", type=int, default=500)
    c.add_argument("--dry-run", action="store_true", help="판정만 보여 주고 저장하지 않는다")
    sr = sub.add_parser("slack-resummarize", help="저장된 Slack 스레드를 3줄 요약·링크 메시지 포함으로 다시 요약 (0.10.0)")
    sr.add_argument("--limit", type=int, default=500)
    sr.add_argument("--include-none", action="store_true", help="'남길 것 없음' 스레드도 다시 요약")
    ms = sub.add_parser("slack-merge-shares", help="따로 요약된 공유 스레드를 원래 스레드에 합친다 (0.12.0)")
    ms.add_argument("--dry-run", action="store_true", help="합칠 목록만 보여 준다")
    args = p.parse_args()
    db.connect(settings.db_path)
    if args.cmd == "draft":
        asyncio.run(_draft(args.repo, args.number))
    elif args.cmd == "backfill":
        asyncio.run(_backfill(args.repo, args.limit, args.dry_run))
    elif args.cmd == "backfill-pr-times":
        asyncio.run(_backfill_pr_times(args.repo, args.limit, args.dry_run))
    elif args.cmd == "reextract":
        asyncio.run(_reextract(args.repo))
    elif args.cmd == "summarize":
        asyncio.run(_summarize(args.limit, args.dry_run))
    elif args.cmd == "slack-merge-shares":
        asyncio.run(_slack_merge_shares(args.dry_run))
    elif args.cmd == "slack-resummarize":
        asyncio.run(_slack_resummarize(args.limit, args.include_none))
    elif args.cmd == "detect-changes":
        asyncio.run(_detect_changes(args.limit, args.dry_run))


if __name__ == "__main__":
    main()
