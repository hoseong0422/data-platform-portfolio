"""데이터 접근. 모든 저장 경로는 여기를 통과한다 (CLAUDE.md 불변조건 1).

- 사람·외부에서 온 텍스트는 저장 직전 `redact()` 를 통과한다 (D-11).
- 함수는 모두 동기이고 안에서 트랜잭션을 끝낸다 — 트랜잭션이 await(LLM·Slack·GitHub 호출)를
  가로지르지 않게 하기 위해서다 (db.py 참고).
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from . import db
from .config import settings
from .extract import FileChange
from .redaction import redact_text


class NotFound(LookupError):
    pass


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rows(cur: sqlite3.Cursor) -> list[dict[str, Any]]:
    return [dict(r) for r in cur.fetchall()]


# ================================================================ 레포·커서
def ensure_repo(host: str, external_id: int, full_name: str) -> int:
    with db.tx() as c:
        c.execute(
            """INSERT INTO repositories (host, external_id, full_name) VALUES (?, ?, ?)
               ON CONFLICT (host, external_id) DO UPDATE SET full_name = excluded.full_name""",
            (host, external_id, full_name),
        )
        return c.execute(
            "SELECT id FROM repositories WHERE host = ? AND external_id = ?", (host, external_id)
        ).fetchone()[0]


def cursor(repository_id: int) -> dict[str, Any]:
    """최초 호출 시 지금을 기준점으로 잡는다 — 과거 머지 PR 에 DM 을 일괄 발송하지 않기 위해서다."""
    with db.tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO sync_cursors (repository_id, merged_since) VALUES (?, ?)",
            (repository_id, _now()),
        )
        return dict(c.execute("SELECT * FROM sync_cursors WHERE repository_id = ?", (repository_id,)).fetchone())


def set_cursor(repository_id: int, *, merged_since: str | None = None) -> None:
    with db.tx() as c:
        if merged_since:
            c.execute("UPDATE sync_cursors SET merged_since = ? WHERE repository_id = ?", (merged_since, repository_id))
        c.execute("UPDATE sync_cursors SET last_poll_at = ? WHERE repository_id = ?", (_now(), repository_id))


# ================================================================ PR 수집
def upsert_pull(
    repository_id: int,
    pr: dict[str, Any],
    files: list[FileChange],
    assets: list[tuple[str, str]],
    work_items: list[tuple[str, str]],
    revert_targets: list[int],
) -> int:
    """GitHub PR 응답(dict)을 저장하고 subject_id 를 돌려준다. 다시 불러도 같은 결과(멱등)."""
    title = redact_text(pr["title"]) or ""
    body = redact_text(pr.get("body") or "") or ""
    with db.tx() as c:
        c.execute(
            """INSERT INTO subjects (kind, repository_id, external_key, title, state)
               VALUES ('pull_request', ?, ?, ?, ?)
               ON CONFLICT (kind, repository_id, external_key) DO UPDATE SET title = excluded.title, state = excluded.state""",
            (repository_id, str(pr["number"]), title, "merged" if pr.get("merged_at") else pr["state"]),
        )
        sid = c.execute(
            "SELECT id FROM subjects WHERE kind = 'pull_request' AND repository_id = ? AND external_key = ?",
            (repository_id, str(pr["number"])),
        ).fetchone()[0]
        c.execute(
            """INSERT INTO pull_requests (subject_id, repository_id, number, author_login, author_id, head_ref,
                                          base_ref, head_sha, merge_sha, merged_at, body, opened_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (subject_id) DO UPDATE SET author_login = excluded.author_login, head_sha = excluded.head_sha,
                   merge_sha = excluded.merge_sha, merged_at = excluded.merged_at, body = excluded.body,
                   opened_at = COALESCE(excluded.opened_at, pull_requests.opened_at)""",
            (
                sid, repository_id, pr["number"], pr["user"]["login"], pr["user"]["id"], pr["head"]["ref"],
                pr["base"]["ref"], pr["head"]["sha"], pr.get("merge_commit_sha"), pr.get("merged_at"), body,
                pr.get("created_at"),
            ),
        )
        c.execute("DELETE FROM pr_files WHERE subject_id = ?", (sid,))
        c.executemany(
            "INSERT INTO pr_files (subject_id, path, status, additions, deletions) VALUES (?, ?, ?, ?, ?)",
            [(sid, f.path, f.status, f.additions, f.deletions) for f in files],
        )
        c.execute("DELETE FROM assets WHERE subject_id = ?", (sid,))
        c.executemany("INSERT INTO assets VALUES (?, ?, ?)", [(sid, t, k) for t, k in assets])
        c.execute("DELETE FROM subject_work_items WHERE subject_id = ?", (sid,))
        for key, source in work_items:
            c.execute("INSERT OR IGNORE INTO work_items (namespace, key) VALUES ('jira', ?)", (key,))
            wid = c.execute("SELECT id FROM work_items WHERE namespace = 'jira' AND key = ?", (key,)).fetchone()[0]
            c.execute("INSERT INTO subject_work_items VALUES (?, ?, ?)", (sid, wid, source))
        c.execute("DELETE FROM subject_links WHERE source_id = ? AND relation = 'reverts'", (sid,))
        for n in revert_targets:
            # 대상 PR 이 아직 수집 전이면(ContextHub 도입 전 PR) 연결하지 않는다
            row = c.execute(
                "SELECT subject_id FROM pull_requests WHERE repository_id = ? AND number = ?", (repository_id, n)
            ).fetchone()
            if row:
                c.execute("INSERT OR IGNORE INTO subject_links VALUES (?, ?, 'reverts')", (sid, row[0]))
        return sid


def pulls_without_opened_at(full_name: str | None = None) -> list[dict[str, Any]]:
    """생성 시각(0.15.0 전에 수집해 비어 있음)을 채울 PR. 머지 오래된 순 (D-55)."""
    return _rows(db.conn().execute(
        """SELECT p.subject_id, r.full_name, p.number, p.merged_at FROM pull_requests p
           JOIN repositories r ON r.id = p.repository_id
           WHERE p.opened_at IS NULL AND (:repo IS NULL OR r.full_name = :repo) ORDER BY p.merged_at""",
        {"repo": full_name},
    ))


def set_opened_at(subject_id: int, opened_at: str) -> bool:
    """비어 있을 때만 채운다. 수집이 이미 채운 값은 GitHub 응답 그대로라 덮어쓸 이유가 없다."""
    with db.tx() as c:
        cur = c.execute("UPDATE pull_requests SET opened_at = ? WHERE subject_id = ? AND opened_at IS NULL",
                        (opened_at, subject_id))
        return cur.rowcount == 1


def subject_by_pr(full_name: str, number: int) -> int | None:
    row = db.conn().execute(
        """SELECT p.subject_id FROM pull_requests p JOIN repositories r ON r.id = p.repository_id
           WHERE r.full_name = ? AND p.number = ?""",
        (full_name, number),
    ).fetchone()
    return row[0] if row else None


# ================================================================ job 큐
def enqueue_job(subject_id: int, kind: str, dedupe_key: str, origin: str = "merge") -> int | None:
    with db.tx() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO agent_jobs (subject_id, kind, dedupe_key, origin) VALUES (?, ?, ?, ?)",
            (subject_id, kind, dedupe_key, origin),
        )
        return cur.lastrowid if cur.rowcount else None


def claim_job() -> dict[str, Any] | None:
    with db.tx() as c:
        row = c.execute(
            """UPDATE agent_jobs SET state = 'running', attempts = attempts + 1, updated_at = ?
               WHERE id = (SELECT id FROM agent_jobs WHERE state = 'queued' ORDER BY id LIMIT 1)
               RETURNING *""",
            (_now(),),
        ).fetchone()
        return dict(row) if row else None


def finish_job(job_id: int) -> None:
    with db.tx() as c:
        c.execute("UPDATE agent_jobs SET state = 'done', error = NULL, updated_at = ? WHERE id = ?", (_now(), job_id))


def fail_job(job_id: int, error: str, *, max_attempts: int = 3) -> None:
    with db.tx() as c:
        c.execute(
            """UPDATE agent_jobs SET state = CASE WHEN attempts >= ? THEN 'failed' ELSE 'queued' END,
                   error = ?, updated_at = ? WHERE id = ?""",
            (max_attempts, error[:2000], _now(), job_id),
        )


def recover_jobs() -> int:
    """재시작 시 running 으로 남은 job 을 되돌린다 (교차 리뷰 #9)."""
    with db.tx() as c:
        return c.execute("UPDATE agent_jobs SET state = 'queued' WHERE state = 'running'").rowcount


# ================================================================ 세션 발췌
# 발췌의 실제 만료 시각 (trigger-hitl.md §3, D-53). `e`=excerpts, `p`=pull_requests(LEFT JOIN 가능).
# 머지된 PR 은 max(받은 시각, 머지 시각) + excerpt_ttl_days — 7일을 `gh pr create` 직후부터 세면 오래 열려 있던
# PR 은 머지 뒤 초안을 쓸 때 발췌가 이미 없다. max 는 머지 뒤에 받은 세션 백필(D-40)이 받자마자 만료되지 않게 한다.
# 머지 전·머지 없이 닫힌 PR(폴러가 수집하지 않아 merged_at 이 없다)은 넣을 때 적은 expires_at(받은 시각 +
# excerpt_unmerged_ttl_days)이 상한이다. 저장값을 머지 때 갱신하지 않고 조회할 때 계산해, 계산 위치가 여기 하나다.
_EXCERPT_EXPIRES_SQL = """CASE WHEN p.merged_at IS NOT NULL
    THEN strftime('%Y-%m-%dT%H:%M:%SZ', max(e.created_at, p.merged_at), ?)
    ELSE e.expires_at END"""


def _plus_days(iso: str, days: int) -> str:
    t = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ") + timedelta(days=days)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _merged_ttl() -> str:
    return f"+{settings.excerpt_ttl_days} days"


def add_excerpt(repo_full: str, pr_number: int, github_login: str, session_ref: str, text: str,
                unmerged_ttl_days: int) -> int:
    """`expires_at` 은 머지 전 상한이다. 머지된 PR 의 만료는 조회할 때 머지 시각으로 계산한다 (_EXCERPT_EXPIRES_SQL)."""
    now = _now()
    with db.tx() as c:
        return c.execute(
            """INSERT INTO excerpts (repo_full, pr_number, github_login, session_ref, text, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (repo_full, pr_number, github_login, session_ref, redact_text(text) or "", now,
             _plus_days(now, unmerged_ttl_days)),
        ).lastrowid


def excerpts_for(subject_id: int) -> list[str]:
    """PR 작성자 본인이 보낸 발췌만 돌려준다. 동료 PR 에 내 발췌가 섞이는 사고를 막는다 (교차 리뷰 #2)."""
    rows = db.conn().execute(
        f"""SELECT e.text FROM excerpts e
            JOIN pull_requests p ON p.number = e.pr_number
            JOIN repositories r ON r.id = p.repository_id AND r.full_name = e.repo_full
            WHERE p.subject_id = ? AND lower(e.github_login) = lower(p.author_login)
              AND {_EXCERPT_EXPIRES_SQL} > ?
            ORDER BY e.id""",
        (subject_id, _merged_ttl(), _now()),
    ).fetchall()
    return [r[0] for r in rows]


def my_contexts(github_login: str, state: str | None = None) -> list[dict[str, Any]]:
    """작성자 본인의 노출 중인 맥락 — 세션 백필이 어떤 PR 의 대화를 찾을지 정한다 (D-40)."""
    rows = list_contexts(author=github_login, state=state, limit=1000)
    if not rows:
        return []
    refs = dict(db.conn().execute(
        f"SELECT subject_id, head_ref FROM pull_requests WHERE subject_id IN ({','.join('?' * len(rows))})",
        [r["subject_id"] for r in rows]).fetchall())
    return [{"subject_id": r["subject_id"], "repo": r["repo"], "number": r["number"], "title": r["title"],
             "head_ref": refs.get(r["subject_id"]), "merged_at": r["merged_at"], "state": r["state"]} for r in rows]


def subject_of_pr(repo_full: str, number: int) -> int | None:
    row = db.conn().execute(
        """SELECT p.subject_id FROM pull_requests p JOIN repositories r ON r.id = p.repository_id
           WHERE r.full_name = ? AND p.number = ?""", (repo_full, number)).fetchone()
    return row[0] if row else None


def purge_excerpts(subject_id: int | None = None) -> int:
    """만료된 발췌를 지운다. subject_id 를 주면 그 PR 의 발췌도 만료와 상관없이 지운다 (결정·공개 내리기·백필 재작성 뒤)."""
    with db.tx() as c:
        n = c.execute(
            f"""DELETE FROM excerpts WHERE id IN (
                    SELECT e.id FROM excerpts e
                    LEFT JOIN repositories r ON r.full_name = e.repo_full
                    LEFT JOIN pull_requests p ON p.repository_id = r.id AND p.number = e.pr_number
                    WHERE {_EXCERPT_EXPIRES_SQL} <= ?)""",
            (_merged_ttl(), _now()),
        ).rowcount
        if subject_id is not None:
            n += c.execute(
                """DELETE FROM excerpts WHERE (repo_full, pr_number) IN (
                       SELECT r.full_name, p.number FROM pull_requests p JOIN repositories r ON r.id = p.repository_id
                       WHERE p.subject_id = ?)""",
                (subject_id,),
            ).rowcount
        return n


# ================================================================ revision
def add_revision(
    subject_id: int,
    *,
    action: str,
    markdown: str,
    question: str | None,
    quality: str,
    refs: list[str],
    agent_model: str,
    inputs_digest: str,
    review_notes: list[dict[str, str]] | None = None,
    origin: str = "merge",
    publish: bool = False,
    source: str = "agent",
    edited_by: str | None = None,
) -> int:
    """새 revision 을 만들고 아직 결정되지 않은 이전 revision 은 superseded 로 닫는다 (교차 리뷰 #10).

    origin=backfill 이거나 publish=True(DM 확인을 끈 기본 경로)면 바로 current 로 노출한다.
    노출 상태(정리됨·근거 필요·사소함)는 승인 여부가 아니라 내용으로 정한다 — state_of() (D-34).
    """
    status = "question" if action == "ask_why" else "proposed"
    with db.tx() as c:
        c.execute(
            "UPDATE context_revisions SET status = 'superseded' WHERE subject_id = ? AND status IN ('proposed', 'question')",
            (subject_id,),
        )
        version = c.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM context_revisions WHERE subject_id = ?", (subject_id,)
        ).fetchone()[0]
        rid = c.execute(
            """INSERT INTO context_revisions (subject_id, version, status, action, markdown, question, quality,
                                              refs_json, agent_model, inputs_digest, review_notes_json, origin,
                                              source, edited_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                subject_id, version, status, action, redact_text(markdown) or "", redact_text(question),
                quality, json.dumps(refs, ensure_ascii=False), agent_model, inputs_digest,
                redact_text(json.dumps(review_notes or [], ensure_ascii=False)), origin,
                source, edited_by,
            ),
        ).lastrowid
        # 백필이거나 DM 확인을 끈 경우(기본) 머지 즉시 공개
        # 제출 전 코멘트는 옛 본문의 줄을 가리키므로 새 버전이 나오면 outdated (quote 는 남는다)
        c.execute("""UPDATE context_comments SET status = 'outdated', updated_at = ?
                     WHERE subject_id = ? AND status = 'pending'""", (_now(), subject_id))
        if publish or origin == "backfill":
            c.execute("INSERT OR REPLACE INTO subject_current VALUES (?, ?)", (subject_id, rid))
            _reindex(c, subject_id)
        return rid


def revision(revision_id: int) -> dict[str, Any]:
    row = db.conn().execute("SELECT * FROM context_revisions WHERE id = ?", (revision_id,)).fetchone()
    if not row:
        raise NotFound(f"revision {revision_id}")
    return dict(row)


def latest_markdown(subject_id: int) -> str | None:
    row = db.conn().execute(
        "SELECT markdown FROM context_revisions WHERE subject_id = ? ORDER BY version DESC LIMIT 1", (subject_id,)
    ).fetchone()
    return row[0] if row else None


def has_job(dedupe_key: str) -> bool:
    return db.conn().execute("SELECT 1 FROM agent_jobs WHERE dedupe_key = ?", (dedupe_key,)).fetchone() is not None


def decide(revision_id: int, status: str, slack_user: str, note: str | None = None) -> bool:
    """open 상태(proposed/question)인 최신 revision 일 때만 전이한다. 오래된 버튼은 False."""
    assert status in ("approved", "rejected")
    with db.tx() as c:
        cur = c.execute(
            """UPDATE context_revisions SET status = ?, decided_by = ?, decided_at = ?, decision_note = ?
               WHERE id = ? AND status IN ('proposed', 'question')""",
            (status, slack_user, _now(), redact_text(note), revision_id),
        )
        if not cur.rowcount:
            return False
        sid = c.execute("SELECT subject_id FROM context_revisions WHERE id = ?", (revision_id,)).fetchone()[0]
        if status == "approved":
            c.execute("INSERT OR REPLACE INTO subject_current VALUES (?, ?)", (sid, revision_id))
            _reindex(c, sid)
        else:
            # 백필로 노출 중이던 초안을 작성자가 거절하면 노출도 내린다
            if c.execute("DELETE FROM subject_current WHERE subject_id = ? AND revision_id = ?",
                         (sid, revision_id)).rowcount:
                c.execute("DELETE FROM context_fts WHERE subject_id = ?", (sid,))
    # 결정이 끝났으면 발췌는 더 쓰이지 않는다 (재작성은 직전 revision 본문을 입력으로 쓴다, 교차 리뷰 #13)
    purge_excerpts(sid)
    return True


def add_author_input(revision_id: int, kind: str, text: str, slack_user: str) -> int:
    with db.tx() as c:
        sid = c.execute("SELECT subject_id FROM context_revisions WHERE id = ?", (revision_id,)).fetchone()[0]
        return c.execute(
            "INSERT INTO author_inputs (subject_id, revision_id, kind, text, slack_user) VALUES (?, ?, ?, ?, ?)",
            (sid, revision_id, kind, redact_text(text) or "", slack_user),
        ).lastrowid


def author_inputs(subject_id: int) -> list[dict[str, Any]]:
    return _rows(
        db.conn().execute(
            "SELECT kind, text, created_at FROM author_inputs WHERE subject_id = ? ORDER BY id", (subject_id,)
        )
    )


def reindex(subject_id: int) -> None:
    """자산을 다시 뽑은 뒤 검색 색인을 맞춘다. 노출 중인 맥락이 없으면 아무 일도 하지 않는다."""
    with db.tx() as c:
        _reindex(c, subject_id)


def _reindex(c: sqlite3.Connection, subject_id: int) -> None:
    c.execute("DELETE FROM context_fts WHERE subject_id = ?", (subject_id,))
    c.execute(
        """INSERT INTO context_fts (title, markdown, assets, work_items, subject_id)
           SELECT s.title, r.markdown,
                  (SELECT group_concat(asset_key, ' ') FROM assets a WHERE a.subject_id = s.id),
                  (SELECT group_concat(w.key, ' ') FROM subject_work_items sw JOIN work_items w ON w.id = sw.work_item_id
                   WHERE sw.subject_id = s.id),
                  s.id
           FROM subjects s JOIN subject_current cur ON cur.subject_id = s.id
           JOIN context_revisions r ON r.id = cur.revision_id WHERE s.id = ?""",
        (subject_id,),
    )


# ================================================================ Slack
def sync_people(mapping: dict[str, str]) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM people")
        c.executemany("INSERT INTO people VALUES (?, ?)", list(mapping.items()))


def slack_user_for(github_login: str) -> str | None:
    row = db.conn().execute(
        "SELECT slack_user_id FROM people WHERE lower(github_login) = lower(?)", (github_login,)
    ).fetchone()
    return row[0] if row else None


def record_message(revision_id: int, channel_id: str, ts: str) -> None:
    with db.tx() as c:
        c.execute("INSERT OR REPLACE INTO slack_messages VALUES (?, ?, ?)", (revision_id, channel_id, ts))


def message_for(revision_id: int) -> dict[str, Any] | None:
    row = db.conn().execute("SELECT * FROM slack_messages WHERE revision_id = ?", (revision_id,)).fetchone()
    return dict(row) if row else None


def superseded_posted(subject_id: int, keep: int) -> list[int]:
    rows = db.conn().execute(
        """SELECT r.id FROM context_revisions r JOIN slack_messages m ON m.revision_id = r.id
           WHERE r.subject_id = ? AND r.status = 'superseded' AND r.id != ?""",
        (subject_id, keep),
    ).fetchall()
    return [r[0] for r in rows]


def unposted_revisions() -> list[int]:
    """DM 게시 전에 죽은 경우를 재시작 때 이어서 보낸다."""
    rows = db.conn().execute(
        """SELECT r.id FROM context_revisions r LEFT JOIN slack_messages m ON m.revision_id = r.id
           WHERE r.status IN ('proposed', 'question') AND r.origin = 'merge' AND m.revision_id IS NULL
             AND r.id NOT IN (SELECT revision_id FROM subject_current)
           ORDER BY r.id"""
    ).fetchall()
    return [r[0] for r in rows]


# ================================================================ 조회
def pull_bundle(subject_id: int) -> dict[str, Any]:
    """에이전트 입력·DM·MCP 가 공통으로 쓰는 PR 묶음."""
    c = db.conn()
    pr = c.execute(
        """SELECT s.id AS subject_id, s.title, s.state, p.*, r.full_name, r.host FROM subjects s
           JOIN pull_requests p ON p.subject_id = s.id JOIN repositories r ON r.id = p.repository_id
           WHERE s.id = ?""",
        (subject_id,),
    ).fetchone()
    if not pr:
        raise NotFound(f"subject {subject_id}")
    out = dict(pr)
    out["files"] = _rows(c.execute("SELECT path, status, additions, deletions FROM pr_files WHERE subject_id = ?", (subject_id,)))
    out["assets"] = _rows(c.execute("SELECT asset_type, asset_key FROM assets WHERE subject_id = ?", (subject_id,)))
    out["work_items"] = _rows(
        c.execute(
            """SELECT w.key, sw.source FROM subject_work_items sw JOIN work_items w ON w.id = sw.work_item_id
               WHERE sw.subject_id = ?""",
            (subject_id,),
        )
    )
    out["reverts"] = _rows(
        c.execute(
            """SELECT p.number, s.title FROM subject_links l JOIN subjects s ON s.id = l.target_id
               JOIN pull_requests p ON p.subject_id = s.id WHERE l.source_id = ? AND l.relation = 'reverts'""",
            (subject_id,),
        )
    )
    out["reverted_by"] = _rows(
        c.execute(
            """SELECT p.number, s.title FROM subject_links l JOIN subjects s ON s.id = l.source_id
               JOIN pull_requests p ON p.subject_id = s.id WHERE l.target_id = ? AND l.relation = 'reverts'""",
            (subject_id,),
        )
    )
    out["later"] = later_changes(subject_id)
    out["changed_by"] = _rows(
        c.execute(
            """SELECT g.full_name, p.number, s.title, ch.what FROM context_changes ch JOIN subjects s ON s.id = ch.source_id
               JOIN pull_requests p ON p.subject_id = s.id JOIN repositories g ON g.id = p.repository_id
               WHERE ch.target_id = ? ORDER BY p.merged_at""",
            (subject_id,),
        )
    )
    cur = c.execute(
        """SELECT r.* FROM subject_current sc JOIN context_revisions r ON r.id = sc.revision_id WHERE sc.subject_id = ?""",
        (subject_id,),
    ).fetchone()
    out["current"] = dict(cur) if cur else None
    # 출처 표시용: 작성자가 이유·의견을 준 적이 있나 (D-34)
    out["has_author_input"] = c.execute(
        """SELECT 1 FROM author_inputs WHERE subject_id = ?
           UNION SELECT 1 FROM context_comments WHERE subject_id = ? AND status IN ('submitted', 'applied', 'partial')
           LIMIT 1""", (subject_id, subject_id)).fetchone() is not None
    out["siblings"] = _rows(
        c.execute(
            """SELECT DISTINCT w.key, p.number, s.title, p.merged_at FROM subject_work_items me
               JOIN subject_work_items sw ON sw.work_item_id = me.work_item_id
               JOIN work_items w ON w.id = me.work_item_id
               JOIN subjects s ON s.id = sw.subject_id JOIN pull_requests p ON p.subject_id = s.id
               WHERE me.subject_id = ? AND me.source != 'branch' AND sw.source != 'branch'
               ORDER BY p.merged_at""",
            (subject_id,),
        )
    )
    return out


def related_contexts(subject_id: int, limit: int = 5) -> list[dict[str, Any]]:
    """같은 작업 키·같은 자산을 다룬 **승인된** 과거 맥락. 에이전트에 참고로 넣는다."""
    return _rows(
        db.conn().execute(
            """SELECT DISTINCT p.number, s.title, r.markdown, p.merged_at FROM subjects s
               JOIN subject_current sc ON sc.subject_id = s.id JOIN context_revisions r ON r.id = sc.revision_id
               JOIN pull_requests p ON p.subject_id = s.id
               WHERE s.id != :sid AND (
                   s.id IN (SELECT sw.subject_id FROM subject_work_items sw WHERE sw.source != 'branch' AND sw.work_item_id IN
                            (SELECT work_item_id FROM subject_work_items WHERE subject_id = :sid AND source != 'branch'))
                   OR s.id IN (SELECT a.subject_id FROM assets a JOIN assets mine
                               ON mine.asset_type = a.asset_type AND mine.asset_key = a.asset_key WHERE mine.subject_id = :sid))
               ORDER BY p.merged_at DESC LIMIT :lim""",
            {"sid": subject_id, "lim": limit},
        )
    )



def prior_contexts(subject_id: int, limit: int = 5) -> list[dict[str, Any]]:
    """이 PR 보다 **먼저** 머지된, 같은 작업 키·자산을 다룬 공개 맥락. 결정 변경(바뀜) 판정의 비교 대상 (D-45)."""
    return _rows(
        db.conn().execute(
            """SELECT DISTINCT s.id AS subject_id, g.full_name, p.number, s.title, r.markdown, p.merged_at
               FROM subjects s JOIN subject_current sc ON sc.subject_id = s.id
               JOIN context_revisions r ON r.id = sc.revision_id
               JOIN pull_requests p ON p.subject_id = s.id JOIN repositories g ON g.id = p.repository_id
               WHERE s.id != :sid AND p.merged_at < (SELECT merged_at FROM pull_requests WHERE subject_id = :sid) AND (
                   s.id IN (SELECT sw.subject_id FROM subject_work_items sw WHERE sw.source != 'branch' AND sw.work_item_id IN
                            (SELECT work_item_id FROM subject_work_items WHERE subject_id = :sid AND source != 'branch'))
                   OR s.id IN (SELECT a.subject_id FROM assets a JOIN assets mine
                               ON mine.asset_type = a.asset_type AND mine.asset_key = a.asset_key WHERE mine.subject_id = :sid))
               ORDER BY p.merged_at DESC LIMIT :lim""",
            {"sid": subject_id, "lim": limit},
        )
    )


def set_changes(source_id: int, changes: list[tuple[int, str]], model: str) -> None:
    """이 PR 이 바꾼 앞선 PR 들. 다시 쓰면 통째로 바꾼다 (D-45)."""
    with db.tx() as c:
        c.execute("DELETE FROM context_changes WHERE source_id = ?", (source_id,))
        c.executemany("INSERT OR REPLACE INTO context_changes (source_id, target_id, what, model) VALUES (?, ?, ?, ?)",
                      [(source_id, t, redact_text(w) or "", model) for t, w in changes if t != source_id])


def later_changes(subject_id: int, limit: int = 5) -> list[dict[str, Any]]:
    """이 PR 뒤에 같은 DAG·테이블·작업 키를 바꾼 PR (결정적, D-45). 바뀜 판정이 놓쳐도 독자가 최신을 보게 한다.
    module 자산은 범위가 넓어(디렉토리 전체) 넣지 않는다."""
    return _rows(
        db.conn().execute(
            """SELECT DISTINCT g.full_name, p.number, s.title, p.merged_at FROM subjects s
               JOIN subject_current sc ON sc.subject_id = s.id
               JOIN pull_requests p ON p.subject_id = s.id JOIN repositories g ON g.id = p.repository_id
               WHERE s.id != :sid AND p.merged_at > (SELECT merged_at FROM pull_requests WHERE subject_id = :sid) AND (
                   s.id IN (SELECT sw.subject_id FROM subject_work_items sw WHERE sw.source != 'branch' AND sw.work_item_id IN
                            (SELECT work_item_id FROM subject_work_items WHERE subject_id = :sid AND source != 'branch'))
                   OR s.id IN (SELECT a.subject_id FROM assets a JOIN assets mine
                               ON mine.asset_type = a.asset_type AND mine.asset_key = a.asset_key
                               WHERE mine.subject_id = :sid AND mine.asset_type != 'module'))
               ORDER BY p.merged_at LIMIT :lim""",
            {"sid": subject_id, "lim": limit},
        )
    )

_TERM_STRIP = "\"'`()[]{}<>,;:!?·"
_MAX_TERMS = 8


def search_terms(query: str) -> list[str]:
    """검색어를 단어로 나눈다. `a.b.c`·`TICKET`·`P001_x` 처럼 식별자 안의 . _ - 는 단어에 남긴다.
    한 글자 단어(조사·"왜" 등)는 거의 모든 맥락에 걸려 순위를 흐리므로 뺀다 — 단, 그것밖에 없으면 남긴다."""
    seen: list[str] = []
    for raw in query.split():
        t = raw.strip(_TERM_STRIP).lower()
        if t and t not in seen:
            seen.append(t)
    longer = [t for t in seen if len(t) >= 2]
    return (longer or seen)[:_MAX_TERMS]


def _snippet(text: str, terms: list[str], width: int = 60) -> str:
    low = text.lower()
    hits = sorted((low.find(t), t) for t in terms if t in low)
    if not hits:
        return " ".join(text[:width * 2].split())
    pos, term = hits[0]
    a, b = max(0, pos - width), min(len(text), pos + len(term) + width)
    s = text[a:pos] + "[" + text[pos:pos + len(term)] + "]" + text[pos + len(term):b]
    return ("…" if a else "") + " ".join(s.split()) + ("…" if b < len(text) else "")


_BM25_K1, _BM25_B = 1.2, 0.75
_META_WEIGHT = 2      # 제목·자산·작업 키에 나온 단어는 본문보다 두 번 센다 (BM25F 의 필드 가중치를 단순화)


def search(query: str, limit: int = 10) -> list[dict[str, Any]]:
    """노출 중인 맥락을 **단어 단위 BM25** 로 찾는다 (D-38·D-39).

    단어 하나라도 있으면 후보이고, 순위는 단어별 BM25 점수의 합이다.
      - 드문 단어일수록 가중치가 크다(IDF) — "원복" 이 맞은 맥락이 "변경" 여럿이 맞은 맥락보다 앞선다
      - 한 맥락에 많이 나와도 점수가 끝없이 오르지 않는다(k1)
      - 긴 맥락은 깎는다(b) — 길어서 우연히 여러 단어가 걸린 맥락이 위로 오지 않게
    trigram 색인(`bm25()`)은 2음절 한국어(정산·중복)를 못 세서, 지금 맥락 수(수천 건 이하)에서는 현재 공개본을
    훑어 직접 센다. 맥락이 수만 건이 되면 bigram 색인으로 옮긴다(검색 함수 안쪽만 바뀐다).
    검색어가 구절 그대로 있으면 가장 센 단어 하나만큼 더한다. state 는 documented·needs_why·trivial (D-34)."""
    terms = search_terms(query)
    if not terms:
        return []
    c = db.conn()
    docs = []
    for sid, title, md, assets, wis in c.execute(
            "SELECT subject_id, title, markdown, assets, work_items FROM context_fts").fetchall():
        meta = " ".join(x or "" for x in (title, assets, wis)).lower()
        body = (md or "").lower()
        tf = {t: body.count(t) + _META_WEIGHT * meta.count(t) for t in terms}
        docs.append((sid, title, md, len(meta) + len(body), tf, meta + " " + body))
    if not docs:
        return []
    n = len(docs)
    avgdl = sum(d[3] for d in docs) / n or 1.0
    df = {t: sum(1 for d in docs if d[4][t]) for t in terms}
    idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in terms}
    phrase = " ".join(query.lower().split())
    scored = []
    for sid, title, md, dl, tf, text in docs:
        hit = [t for t in terms if tf[t]]
        if not hit:
            continue
        norm = _BM25_K1 * (1 - _BM25_B + _BM25_B * dl / avgdl)
        score = sum(idf[t] * tf[t] * (_BM25_K1 + 1) / (tf[t] + norm) for t in hit)
        if len(terms) > 1 and phrase in text:
            score += max(idf.values())
        scored.append((-score, sid, title, md, hit))
    scored.sort(key=lambda x: x[:2])
    top = scored[:limit]
    if not top:
        return []
    # PR 참조와 시각도 함께 돌려준다 (0.15.0, D-55). 검색 결과 한 줄만으로 context_get_pr(repo, number) 를 부를 수 있게 한다
    meta = {r["subject_id"]: dict(r) for r in c.execute(
        f"""SELECT sc.subject_id, {_STATE_SQL} AS state, g.full_name, p.number, p.merged_at, p.opened_at
            FROM subject_current sc JOIN context_revisions r ON r.id = sc.revision_id
            JOIN pull_requests p ON p.subject_id = sc.subject_id JOIN repositories g ON g.id = p.repository_id
            WHERE sc.subject_id IN ({",".join("?" * len(top))})""", [x[1] for x in top])}
    empty = {"state": None, "full_name": None, "number": None, "merged_at": None, "opened_at": None}
    return [{**empty, **meta.get(sid, {}), "subject_id": sid, "title": title, "snippet": _snippet(md or title, hit),
             "matched": len(hit), "terms": len(terms), "score": round(-neg, 3)}
            for neg, sid, title, md, hit in top]


def _like_escape(t: str) -> str:
    return t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def subjects_by_asset(asset_key: str) -> list[int]:
    rows = db.conn().execute(
        """SELECT a.subject_id FROM assets a JOIN pull_requests p ON p.subject_id = a.subject_id
           WHERE a.asset_key = ? ORDER BY p.merged_at DESC""",
        (asset_key,),
    ).fetchall()
    return [r[0] for r in rows]


def subjects_by_work_item(key: str) -> list[int]:
    rows = db.conn().execute(
        """SELECT sw.subject_id FROM subject_work_items sw JOIN work_items w ON w.id = sw.work_item_id
           JOIN pull_requests p ON p.subject_id = sw.subject_id WHERE w.key = ? ORDER BY p.merged_at""",
        (key.upper(),),
    ).fetchall()
    return [r[0] for r in rows]


# ================================================================ UI (0.4.0)
# 노출 상태 — UI·MCP 라벨의 공통 기준 (D-34). 모든 PR 이 자동 공개되므로 "작성자가 승인했나" 가 아니라
# **맥락 내용이 충분한가** 로 나눈다. 누가 썼는지는 상태가 아니라 출처(source·author_inputs)로 따로 보인다.
#   trivial   : 에이전트가 사소한 변경으로 판단 (작성자가 직접 고쳤으면 정리됨)
#   needs_why : "왜" 의 근거가 없다 — 에이전트 질문(ask_why) 이거나 근거 부족(quality=missing)
#   documented: 그 밖 — 근거가 있는 맥락(정리됨)
_STATE_SQL = """CASE WHEN r.action = 'recommend_skip' AND r.source = 'agent' THEN 'trivial'
                     WHEN r.action = 'ask_why' OR r.quality = 'missing' THEN 'needs_why'
                     ELSE 'documented' END"""


def state_of(rev: dict[str, Any]) -> str:
    """_STATE_SQL 과 같은 판정을 revision dict 로."""
    if rev["action"] == "recommend_skip" and rev.get("source", "agent") == "agent":
        return "trivial"
    if rev["action"] == "ask_why" or rev["quality"] == "missing":
        return "needs_why"
    return "documented"


def unpublish(subject_id: int, revision_id: int, by: str) -> bool:
    """작성자가 공개를 내린다. 노출 중인 revision 일 때만 — 상태와 상관없이 (승인됐던 것도)."""
    with db.tx() as c:
        if not c.execute("DELETE FROM subject_current WHERE subject_id = ? AND revision_id = ?",
                         (subject_id, revision_id)).rowcount:
            return False
        c.execute("DELETE FROM context_fts WHERE subject_id = ?", (subject_id,))
        c.execute("UPDATE context_revisions SET status = 'rejected', decided_by = ?, decided_at = ? WHERE id = ?",
                  (by, _now(), revision_id))
    purge_excerpts(subject_id)
    return True


def list_contexts(
    *, repo: str | None = None, author: str | None = None, state: str | None = None,
    asset: str | None = None, work_item: str | None = None, q: str | None = None, limit: int = 200,
) -> list[dict[str, Any]]:
    """노출 중인 맥락 목록. 최근 머지 순(같은 시각이면 나중에 수집한 것 먼저).

    UI 목록과 MCP context_recent(D-56)가 쓴다. 노출 중 = subject_current 에 있는 맥락이라, 공개를 내린 맥락은 빠진다."""
    where, args = [], []
    if repo:
        where.append("g.full_name = ?"); args.append(repo)
    if author:
        where.append("lower(p.author_login) = lower(?)"); args.append(author)
    if state:
        where.append(f"({_STATE_SQL}) = ?"); args.append(state)
    if asset:
        where.append("s.id IN (SELECT subject_id FROM assets WHERE asset_key = ?)"); args.append(asset)
    if work_item:
        where.append("""s.id IN (SELECT sw.subject_id FROM subject_work_items sw JOIN work_items w ON w.id = sw.work_item_id
                                 WHERE w.key = ?)"""); args.append(work_item.upper())
    for t in search_terms(q or ""):     # 목록 필터는 좁히는 용도라 모든 단어가 있어야 한다 (MCP 검색은 OR, D-38)
        like = f"%{_like_escape(t)}%"
        where.append("(s.title LIKE ? ESCAPE '\\' OR r.markdown LIKE ? ESCAPE '\\')"); args += [like, like]
    sql = f"""SELECT s.id AS subject_id, g.full_name AS repo, p.number, s.title, p.author_login, p.merged_at, p.opened_at,
                     r.id AS revision_id, r.version, r.question, r.markdown, {_STATE_SQL} AS state,
                     (SELECT group_concat(asset_key, ' ') FROM assets a WHERE a.subject_id = s.id) AS assets
              FROM subjects s JOIN pull_requests p ON p.subject_id = s.id JOIN repositories g ON g.id = p.repository_id
              JOIN subject_current sc ON sc.subject_id = s.id JOIN context_revisions r ON r.id = sc.revision_id
              {"WHERE " + " AND ".join(where) if where else ""}
              ORDER BY p.merged_at DESC, s.id DESC LIMIT ?"""
    from .rendering import summary_of

    rows = _rows(db.conn().execute(sql, (*args, limit)))
    for r in rows:                      # 목록에는 본문 대신 맨 위 요약만 (0.9.0)
        r["summary"] = summary_of(r.pop("markdown") or "")
    return rows


def state_counts() -> dict[str, int]:
    rows = db.conn().execute(
        f"""SELECT {_STATE_SQL} AS state, count(*) FROM subject_current sc
            JOIN context_revisions r ON r.id = sc.revision_id GROUP BY 1"""
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def facets() -> dict[str, list[str]]:
    c = db.conn()
    return {
        "repos": [r[0] for r in c.execute("SELECT full_name FROM repositories ORDER BY full_name")],
        "authors": [r[0] for r in c.execute("SELECT DISTINCT author_login FROM pull_requests ORDER BY 1")],
    }


def revisions(subject_id: int) -> list[dict[str, Any]]:
    return _rows(db.conn().execute(
        """SELECT id, version, status, action, origin, source, edited_by, decided_by, decided_at, created_at, agent_model
           FROM context_revisions WHERE subject_id = ? ORDER BY version DESC""", (subject_id,)))


def open_jobs(subject_id: int) -> int:
    return db.conn().execute(
        "SELECT count(*) FROM agent_jobs WHERE subject_id = ? AND state IN ('queued', 'running')", (subject_id,)
    ).fetchone()[0]


# ================================================================ 리뷰 코멘트 (0.5.0, D-35)
COMMENT_MAX_CHARS = 1000
REVIEW_MAX_COMMENTS = 20


def add_comment(subject_id: int, revision_id: int, line_no: int | None, quote: str | None, body: str,
                author_email: str) -> int:
    with db.tx() as c:
        return c.execute(
            """INSERT INTO context_comments (subject_id, revision_id, line_no, quote, body, author_email)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (subject_id, revision_id, line_no, redact_text(quote), redact_text(body[:COMMENT_MAX_CHARS]) or "",
             author_email),
        ).lastrowid


def comments(subject_id: int) -> list[dict[str, Any]]:
    return _rows(db.conn().execute(
        "SELECT * FROM context_comments WHERE subject_id = ? ORDER BY id", (subject_id,)))


def comment(comment_id: int) -> dict[str, Any] | None:
    row = db.conn().execute("SELECT * FROM context_comments WHERE id = ?", (comment_id,)).fetchone()
    return dict(row) if row else None


def close_comment(comment_id: int, status: str) -> bool:
    """pending 코멘트를 지우거나(dismissed) 작성자가 반영하지 않기로 한다."""
    assert status in ("dismissed",)
    with db.tx() as c:
        return c.execute(
            "UPDATE context_comments SET status = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
            (status, _now(), comment_id)).rowcount > 0


def submit_review(subject_id: int, revision_id: int) -> tuple[str | None, int, int]:
    """현재 버전의 pending 코멘트를 오래된 것부터 최대 REVIEW_MAX_COMMENTS 개 제출하고 revise job 을 건다.
    (review_key, 제출 수, 남은 수) 를 돌려준다."""
    with db.tx() as c:
        ids = [r[0] for r in c.execute(
            """SELECT id FROM context_comments WHERE subject_id = ? AND revision_id = ? AND status = 'pending'
               ORDER BY id""", (subject_id, revision_id))]
        if not ids:
            return None, 0, 0
        batch, rest = ids[:REVIEW_MAX_COMMENTS], ids[REVIEW_MAX_COMMENTS:]
        key = f"review:{revision_id}:{batch[0]}-{batch[-1]}"
        c.executemany("UPDATE context_comments SET status = 'submitted', review_key = ?, updated_at = ? WHERE id = ?",
                      [(key, _now(), i) for i in batch])
        origin = c.execute("SELECT origin FROM context_revisions WHERE id = ?", (revision_id,)).fetchone()[0]
        c.execute("INSERT OR IGNORE INTO agent_jobs (subject_id, kind, dedupe_key, origin) VALUES (?, 'revise', ?, ?)",
                  (subject_id, key, origin))
        return key, len(batch), len(rest)


def submitted_comments(subject_id: int) -> list[dict[str, Any]]:
    return _rows(db.conn().execute(
        """SELECT id, line_no, quote, body, author_email FROM context_comments
           WHERE subject_id = ? AND status = 'submitted' ORDER BY id""", (subject_id,)))


def apply_comment_results(results: list[dict[str, Any]], submitted_ids: list[int]) -> None:
    """에이전트가 돌려준 코멘트별 결과를 적는다. 결과를 빠뜨린 코멘트는 partial + 사유로 남긴다."""
    by_id = {int(r["id"]): r for r in results if str(r.get("id", "")).isdigit()}
    with db.tx() as c:
        for cid in submitted_ids:
            r = by_id.get(cid)
            status = r["status"] if r and r.get("status") in ("applied", "partial", "declined") else "partial"
            note = (r or {}).get("note") or ("" if r else "에이전트가 결과를 따로 돌려주지 않았다")
            c.execute("UPDATE context_comments SET status = ?, result_note = ?, updated_at = ? WHERE id = ?",
                      (status, redact_text(note), _now(), cid))


# ================================================================ Slack 스레드 수집 미리보기 (D-41)
SLACK_REVIEWS = ("pending", "adopted", "dropped")


def slack_thread_state(channel_id: str, thread_ts: str) -> dict[str, Any] | None:
    """수집기가 다시 요약할지 정할 때 쓴다. 휴지통에서 지운 스레드는 그때의 마지막 답글 ts 로 대답한다 —
    새 답글이 없으면 되살리지 않는다 (D-47)."""
    c = db.conn()
    row = c.execute("SELECT id, last_reply_ts, review FROM slack_threads WHERE channel_id = ? AND thread_ts = ?",
                    (channel_id, thread_ts)).fetchone()
    if row:
        return dict(row)
    row = c.execute("""SELECT NULL AS id, last_reply_ts, 'purged' AS review FROM slack_thread_tombstones
                       WHERE channel_id = ? AND thread_ts = ?""", (channel_id, thread_ts)).fetchone()
    return dict(row) if row else None


def purge_dropped_slack_threads(days: int) -> int:
    """버린 지 days 일이 지난 스레드를 지운다(요약 내용째). 되살아나지 않게 묘비만 남긴다 (D-47)."""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db.tx() as c:
        rows = c.execute("""SELECT id, channel_id, thread_ts, last_reply_ts FROM slack_threads
                            WHERE review = 'dropped' AND reviewed_at < ?""", (cutoff,)).fetchall()
        for r in rows:
            shares = c.execute("SELECT channel_id, thread_ts, last_reply_ts FROM slack_threads WHERE shared_into = ?",
                               (r["id"],)).fetchall()
            for s in [r, *shares]:                      # 합쳐진 공유 스레드도 같이 지우고 되살리지 않는다
                c.execute("INSERT OR REPLACE INTO slack_thread_tombstones VALUES (?, ?, ?, ?)",
                          (s["channel_id"], s["thread_ts"], s["last_reply_ts"], _now()))
            c.execute("DELETE FROM slack_threads WHERE shared_into = ?", (r["id"],))
            c.execute("DELETE FROM slack_threads WHERE id = ?", (r["id"],))
        return len(rows)


def upsert_slack_thread(t: dict[str, Any], *, keep_review: bool = False) -> int:
    """요약을 저장한다. 다시 요약하면 내용을 바꾸고 검토를 대기로 되돌린다 — 바뀐 요약을 다시 봐야 하므로.
    keep_review: 새 답글이 아니라 정리 방식이 바뀌어 다시 요약한 경우(resummarize) 검토 상태를 유지한다."""
    now = _now()
    vals = {
        "channel_id": t["channel_id"], "channel_name": t["channel_name"], "thread_ts": t["thread_ts"],
        "permalink": t["permalink"], "started_at": t["started_at"], "last_reply_ts": t["last_reply_ts"],
        "message_count": t["message_count"],
        "participants_json": json.dumps(t["participants"], ensure_ascii=False),
        "kind": t["kind"], "status": t["status"], "title": redact_text(t["title"]) or "",
        "summary": redact_text(t.get("summary", "")) or "",
        "linked_json": json.dumps(t.get("linked", []), ensure_ascii=False),
        "points_json": redact_text(json.dumps(t["points"], ensure_ascii=False)) or "[]",
        "pr_urls_json": json.dumps(t.get("pr_urls", []), ensure_ascii=False),
        "jira_keys_json": json.dumps(t.get("jira_keys", []), ensure_ascii=False),
        "assets_json": redact_text(json.dumps(t.get("assets", []), ensure_ascii=False)) or "[]",
        "model": t["model"], "inputs_digest": t["inputs_digest"],
    }
    cols = ", ".join(vals)
    marks = ", ".join("?" for _ in vals)
    updates = ", ".join(f"{k} = excluded.{k}" for k in vals if k not in ("channel_id", "thread_ts"))
    with db.tx() as c:
        # 지운 뒤 새 답글로 다시 수집되면 새 스레드로 시작한다
        c.execute("DELETE FROM slack_thread_tombstones WHERE channel_id = ? AND thread_ts = ?",
                  (t["channel_id"], t["thread_ts"]))
        c.execute(
            f"""INSERT INTO slack_threads ({cols}, collected_at, updated_at) VALUES ({marks}, ?, ?)
                ON CONFLICT (channel_id, thread_ts) DO UPDATE SET {updates}, updated_at = excluded.updated_at
                  {"" if keep_review else ", review = 'pending', reviewed_by = NULL, reviewed_at = NULL"}""",
            (*vals.values(), now, now))
        return c.execute("SELECT id FROM slack_threads WHERE channel_id = ? AND thread_ts = ?",
                         (t["channel_id"], t["thread_ts"])).fetchone()[0]


def _slack_row(r: dict[str, Any]) -> dict[str, Any]:
    for k in ("participants", "points", "pr_urls", "jira_keys", "assets", "linked"):
        r[k] = json.loads(r.pop(f"{k}_json") or "[]")
    return r


_SLACK_RECENT = "CAST(last_reply_ts AS REAL) DESC"     # Slack ts 는 epoch 초 문자열


def list_slack_threads(*, review: str = "", include_none: bool = False, limit: int = 300) -> list[dict[str, Any]]:
    where, args = [], []
    if review in SLACK_REVIEWS:
        where.append("review = ?")
        args.append(review)
    elif review != "any":
        where.append("review != 'dropped'")         # 버린 것은 휴지통(review=dropped)에서만 보인다 (D-47)
    where.append("shared_into IS NULL")               # 공유 스레드는 원래 스레드에 합쳐 보인다 (D-50)
    if not include_none:
        where.append("kind != 'none'")
    sql = ("SELECT t.*, (SELECT COUNT(*) FROM slack_threads s WHERE s.shared_into = t.id) AS share_count "
           "FROM slack_threads t" + (f" WHERE {' AND '.join(where)}" if where else ""))
    # 최근 논의가 위 — 마지막 메시지 시각 역순. 요약한 시각(updated_at)으로 줄 세우면 다시 요약할 때마다 순서가 섞인다
    rows = _rows(db.conn().execute(sql + f" ORDER BY {_SLACK_RECENT}, id DESC LIMIT ?", (*args, limit)))
    return [_slack_row(r) for r in rows]


def slack_thread(thread_id: int) -> dict[str, Any] | None:
    row = db.conn().execute("SELECT * FROM slack_threads WHERE id = ?", (thread_id,)).fetchone()
    return _slack_row(dict(row)) if row else None


# ---------------------------------------------------------------- 채택된 Slack 논의 → MCP (D-48)
# 채택(review=adopted)된 스레드만 MCP 가 본다. 대기·버림·남길 것 없음은 보이지 않고, 채택을 풀면 바로 빠진다.
# PR 맥락(subjects)과 섞지 않고 따로 찾아 응답에 덧붙인다 — 출처(사람이 쓴 PR vs Slack 대화 요약)를 구분하기 위해서다.
def _adopted_slack() -> list[dict[str, Any]]:
    rows = _rows(db.conn().execute(
        f"""SELECT * FROM slack_threads WHERE review = 'adopted' AND kind != 'none' AND shared_into IS NULL
            ORDER BY {_SLACK_RECENT}, id DESC"""))
    return [_slack_row(r) for r in rows]


def search_slack(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """채택된 Slack 논의를 단어로 찾는다. 많이 맞은 순, 제목·자산·Jira 키에 맞으면 두 번 센다.
    수십 건 규모라 BM25 없이 단어 수로 충분하다 (D-48)."""
    terms = search_terms(query)
    if not terms:
        return []
    out = []
    for r in _adopted_slack():
        meta = " ".join([r["title"], *r["assets"], *r["jira_keys"], r["channel_name"]]).lower()
        body = " ".join([r["summary"], *(p["text"] for p in r["points"])]).lower()
        hit = [t for t in terms if t in meta or t in body]
        if hit:
            score = sum(_META_WEIGHT if t in meta else 1 for t in hit)
            out.append((-len(hit), -score, -float(r["last_reply_ts"]), {**r, "matched": len(hit), "terms": len(terms),
                                                    "snippet": _snippet(r["summary"] or body, hit)}))
    out.sort(key=lambda x: x[:3])
    return [x[3] for x in out[:limit]]


def _asset_match(a: str, key: str) -> bool:
    """Slack 자산은 원문 표기라 `dataset.table` 처럼 프로젝트가 빠지기도 한다 — 점 경계로 끝이 맞으면 같다고 본다."""
    a, key = a.lower().strip("`"), key.lower().strip("`")
    return a == key or a.endswith("." + key) or key.endswith("." + a)


def slack_by_asset(asset_key: str) -> list[dict[str, Any]]:
    return [r for r in _adopted_slack() if any(_asset_match(a, asset_key) for a in r["assets"])]


def slack_by_work_item(key: str) -> list[dict[str, Any]]:
    return [r for r in _adopted_slack() if key.upper() in {k.upper() for k in r["jira_keys"]}]


def adopted_slack_thread(ref: str) -> dict[str, Any] | None:
    """id(`47`, `slack 47`) 또는 Slack 스레드·메시지 링크로 채택된 스레드 하나."""
    import re

    ref = ref.strip()
    m = re.search(r"/archives/([CG][A-Z0-9]+)/p(\d{10})(\d{6})(?:\?[^\s]*?thread_ts=(\d+\.\d+))?", ref)
    if m:
        ch, ts = m.group(1), m.group(4) or f"{m.group(2)}.{m.group(3)}"
        # 공유 스레드 링크면 합쳐진 원래 스레드로 (D-50)
        row = db.conn().execute("""SELECT o.* FROM slack_threads s JOIN slack_threads o ON o.id = COALESCE(s.shared_into, s.id)
                                   WHERE s.channel_id = ? AND s.thread_ts = ?
                                   AND o.review = 'adopted' AND o.kind != 'none'""", (ch, ts)).fetchone()
    else:
        digits = re.sub(r"\D", "", ref)
        if not digits:
            return None
        row = db.conn().execute("""SELECT * FROM slack_threads WHERE id = ? AND review = 'adopted' AND kind != 'none'
                                   AND shared_into IS NULL""", (int(digits),)).fetchone()
    return _slack_row(dict(row)) if row else None


# ---------------------------------------------------------------- 공유 스레드 (D-50)
def slack_thread_at(channel_id: str, *ts: str | None) -> dict[str, Any] | None:
    """채널의 이 ts 를 부모로 하는 수집된(공유가 아닌) 스레드. 링크가 가리키는 스레드를 찾을 때 쓴다."""
    for t in ts:
        if not t:
            continue
        row = db.conn().execute("""SELECT * FROM slack_threads WHERE channel_id = ? AND thread_ts = ?
                                   AND shared_into IS NULL""", (channel_id, t)).fetchone()
        if row:
            return _slack_row(dict(row))
    return None


def slack_shares(thread_id: int) -> list[dict[str, Any]]:
    rows = _rows(db.conn().execute("SELECT * FROM slack_threads WHERE shared_into = ? ORDER BY thread_ts", (thread_id,)))
    return [_slack_row(r) for r in rows]


def slack_share_candidates(channel_id: str, message_ts: set[str], exclude_id: int | None) -> list[dict[str, Any]]:
    """이 스레드(channel_id, 메시지 ts 들)를 링크로 가리키는, 아직 합쳐지지 않은 수집된 스레드."""
    out = []
    for r in _rows(db.conn().execute("SELECT * FROM slack_threads WHERE shared_into IS NULL AND linked_json != '[]'")):
        r = _slack_row(r)
        if r["id"] == exclude_id:
            continue
        if any(lk["channel_id"] == channel_id and lk["ts"] in message_ts for lk in r["linked"]):
            out.append(r)
    return out


def mark_slack_share(share: dict[str, Any], into_id: int) -> int:
    """공유 스레드를 원래 스레드에 합친다. 요약 내용은 비우고(원래 스레드 요약에 들어간다) 검토 상태는 남긴다.
    공유 스레드가 채택돼 있었으면 원래 스레드가 채택을 이어받는다 (사용자 결정 2026-11-10)."""
    now = _now()
    with db.tx() as c:
        c.execute("DELETE FROM slack_thread_tombstones WHERE channel_id = ? AND thread_ts = ?",
                  (share["channel_id"], share["thread_ts"]))
        c.execute(
            """INSERT INTO slack_threads (channel_id, channel_name, thread_ts, permalink, started_at, last_reply_ts,
                   message_count, participants_json, kind, status, title, points_json, model, inputs_digest,
                   collected_at, updated_at, shared_into)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'none', 'none', ?, '[]', 'share', 'share', ?, ?, ?)
               ON CONFLICT (channel_id, thread_ts) DO UPDATE SET channel_name = excluded.channel_name,
                   permalink = excluded.permalink, last_reply_ts = excluded.last_reply_ts,
                   message_count = excluded.message_count, participants_json = excluded.participants_json,
                   kind = 'none', status = 'none', points_json = '[]', summary = '', linked_json = '[]',
                   shared_into = excluded.shared_into, updated_at = excluded.updated_at""",
            (share["channel_id"], share["channel_name"], share["thread_ts"], share["permalink"], share["started_at"],
             share["last_reply_ts"], share["message_count"], json.dumps(share["participants"], ensure_ascii=False),
             redact_text(share.get("title") or "(공유)") or "(공유)", now, now, into_id))
        row = c.execute("SELECT id, review, reviewed_by FROM slack_threads WHERE channel_id = ? AND thread_ts = ?",
                        (share["channel_id"], share["thread_ts"])).fetchone()
        if row["review"] == "adopted":
            c.execute("""UPDATE slack_threads SET review = 'adopted', reviewed_by = ?, reviewed_at = ?
                         WHERE id = ? AND review != 'adopted'""", (row["reviewed_by"], now, into_id))
        return row["id"]


def slack_counts() -> dict[str, int]:
    rows = db.conn().execute(
        "SELECT kind = 'none' AS skipped, review, COUNT(*) FROM slack_threads WHERE shared_into IS NULL GROUP BY 1, 2").fetchall()
    out = {"total": 0, "none": 0, "pending": 0, "adopted": 0, "dropped": 0}
    for skipped, review, n in rows:
        if review == "dropped":                     # 휴지통은 목록 합계에 넣지 않는다 (D-47)
            out["dropped"] += n
            continue
        out["total"] += n
        out["none" if skipped else review] += n
    return out


def review_slack_thread(thread_id: int, review: str, by: str) -> bool:
    if review not in SLACK_REVIEWS:
        raise ValueError(review)
    with db.tx() as c:
        cur = c.execute("UPDATE slack_threads SET review = ?, reviewed_by = ?, reviewed_at = ? WHERE id = ?",
                        (review, by if review != "pending" else None, _now() if review != "pending" else None,
                         thread_id))
        return cur.rowcount == 1


def start_slack_run() -> int:
    with db.tx() as c:
        return c.execute("INSERT INTO slack_collect_runs (started_at) VALUES (?)", (_now(),)).lastrowid


def finish_slack_run(run_id: int, *, channels: int, threads_seen: int, summarized: int,
                     error: str | None = None) -> None:
    with db.tx() as c:
        c.execute("""UPDATE slack_collect_runs SET finished_at = ?, channels = ?, threads_seen = ?, summarized = ?,
                     error = ? WHERE id = ?""",
                  (_now(), channels, threads_seen, summarized, redact_text(error), run_id))


def last_slack_runs(limit: int = 5) -> list[dict[str, Any]]:
    return _rows(db.conn().execute("SELECT * FROM slack_collect_runs ORDER BY id DESC LIMIT ?", (limit,)))


# ================================================================ 조회 기록 (D-42)
def add_usage(source: str, tool: str, query: str, user_email: str | None, result_ids: list[int],
              duration_ms: int, retention_days: int) -> None:
    """조회 한 건을 남기고, 보관 기간이 지난 기록을 지운다. 조회 경로라 실패해도 호출자가 삼킨다."""
    with db.tx() as c:
        c.execute(
            """INSERT INTO usage_log (at, source, tool, query, user_email, result_count, result_ids, duration_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (_now(), source, tool, (redact_text(query) or "")[:500], user_email, len(result_ids),
             json.dumps(result_ids[:10]), duration_ms))
        cutoff = (datetime.now(UTC) - timedelta(days=retention_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        c.execute("DELETE FROM usage_log WHERE at < ?", (cutoff,))


def usage_rows(since: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM usage_log" + (" WHERE at >= ?" if since else "") + " ORDER BY at, id"
    return _rows(db.conn().execute(sql, (since,) if since else ()))
