#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""과거 Claude 세션으로 "근거 필요" 맥락을 보강한다 — 세션 백필 (D-40).

hook 을 설치하기 전에 머지된 내 PR 은 세션 발췌 없이 PR 자료만으로 맥락이 쓰였다. 그중 "왜" 를 못 찾아
**근거 필요** 로 남은 것만, 이 노트북에 남아 있는 Claude Code 대화 기록(CLI·Desktop Code 탭 모두
`<설정 디렉토리>/projects/*/*.jsonl`)에서 그 PR 을 작업한 대화를 찾아 보낸다. 서버는 근거 필요 상태인 본인 PR
일 때만 받아 에이전트가 다시 쓰고, 다 쓰면 발췌를 지운다. 정리됨·사소함은 건드리지 않는다.

    uv run --script client/backfill_sessions.py            # 미리보기 — 무엇이 어디에 붙는지만 출력
    uv run --script client/backfill_sessions.py --send     # 보내기

PR ↔ 대화 연결
- url    : 대화(도구 결과 포함)에 그 PR 주소가 나온다. 그 세션에서 PR 브랜치로 작업한 부분(없으면 머지 전 전체)
- branch : 대상 레포 폴더에서 PR 브랜치(head_ref)로 작업한 메시지. main·master·develop 은 쓰지 않는다
둘 다 머지 시각 이전, 머지 전 14일 안의 메시지만 쓴다. Claude Code 는 기본 30일 뒤 기록을 지운다.

보내는 것은 hook 과 같다 — 사람 입력과 Claude 답변 텍스트만(도구 결과·코드 블록·태그 블록 제외), 토큰·키 마스킹.
표준 라이브러리만 쓴다 (CLAUDE.md 불변조건 3).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))

import _common as c  # noqa: E402
from _excerpt import records  # noqa: E402
from _redaction import redact_text  # noqa: E402

MAX_CHARS = 150_000
WINDOW = timedelta(days=14)
TRUNK = {"main", "master", "develop"}


def ts(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


_REPO_CACHE: dict[str, str | None] = {}


def repo_of(cwd: str, known: list[str]) -> str | None:
    """작업 폴더의 GitHub 레포. 폴더가 지워졌으면(worktree 정리 등) 폴더 이름으로 추정한다."""
    if cwd in _REPO_CACHE:
        return _REPO_CACHE[cwd]
    found = None
    if cwd and os.path.isdir(cwd):
        out = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"], capture_output=True, text=True)
        m = re.search(r"[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", out.stdout.strip())
        found = m.group(1) if m else None
    if not found:
        base = Path(cwd).name.lower()
        found = next((r for r in known if r.split("/")[1].lower() in base), None)
    _REPO_CACHE[cwd] = found
    return found


def transcripts(dirs: list[Path], days: int) -> list[Path]:
    cutoff = time.time() - days * 86400
    seen, out = set(), []
    for d in dirs:
        for f in sorted((d / "projects").glob("*/*.jsonl")):
            key = f.resolve()
            if key not in seen and f.stat().st_mtime >= cutoff:
                seen.add(key)
                out.append(f)
    return out


_PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")


def first_mentions(lines: list[str], known: list[str]) -> dict[tuple[str, int], int]:
    """세션에서 대상 레포 PR 주소가 처음 나온 줄. hook 이 `gh pr create` 마다 구간을 끊는 것과 같은 경계로 쓴다."""
    first: dict[tuple[str, int], int] = {}
    for n, line in enumerate(lines):
        if "/pull/" not in line:
            continue
        for m in _PR_URL.finditer(line):
            key = (m.group(1), int(m.group(2)))
            if key[0] in known and key not in first:
                first[key] = n
    return first


def match(prs: list[dict], files: list[Path], known: list[str]) -> dict[tuple[str, int], list[dict]]:
    """PR 별로 (세션, 연결 근거, 메시지) 목록.

    url    : 그 PR 주소가 처음 나온 줄까지, 직전 다른 PR 주소가 처음 나온 줄 다음부터 — hook 의 "이번 PR 구간"
    branch : 주소가 안 나왔지만 대상 레포 폴더에서 PR 브랜치로 작업한 메시지
    둘 다 머지 전 14일 안, 머지 시각 이전만."""
    found: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for f in files:
        try:
            recs, lines = records(f)
        except OSError:
            continue
        if not recs:
            continue
        first = first_mentions(lines, known)
        bounds = sorted(first.values())
        for pr in prs:
            merged = ts(pr["merged_at"] or "")
            if not merged:
                continue
            key = (pr["repo"], pr["number"])
            in_window = [r for r in recs if (t := ts(r["ts"])) and merged - WINDOW <= t <= merged]
            if key in first:
                end = first[key]
                start = max((b for b in bounds if b < end), default=-1)
                sel, basis = [r for r in in_window if start < r["line"] <= end], "url"
            else:
                sel = [r for r in in_window if r["branch"] == pr["head_ref"] and pr["head_ref"] not in TRUNK
                       and repo_of(r["cwd"], known) == pr["repo"]]
                basis = "branch"
            if sel:
                found[key].append({"session": f.stem, "basis": basis, "msgs": sel})
    return found


def build_text(sessions: list[dict]) -> str:
    parts = []
    for s in sorted(sessions, key=lambda s: s["msgs"][0]["ts"]):
        head = f"### 세션 {s['session'][:8]} ({s['msgs'][0]['ts'][:10]}, {s['basis']})"
        parts.append(head + "\n" + "\n\n".join(f"[{m['role']}] {m['text']}" for m in s["msgs"]))
    return (redact_text("\n\n".join(parts)) or "")[-MAX_CHARS:]


def api_get(api: str, path: str, token: str) -> dict:
    req = urllib.request.Request(api.rstrip("/") + path, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def api_post(api: str, path: str, payload: dict, token: str) -> tuple[int, dict]:
    req = urllib.request.Request(api.rstrip("/") + path, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, {"reason": e.read()[:200].decode(errors="replace")}


def config_dirs(extra: list[str]) -> list[Path]:
    dirs = [Path.home() / ".claude"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        dirs.append(Path(os.environ["CLAUDE_CONFIG_DIR"]))
    dirs += [Path(d).expanduser() for d in extra]
    return [d for d in dirs if (d / "projects").is_dir()]


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--send", action="store_true", help="미리보기 대신 실제로 보낸다")
    p.add_argument("--days", type=int, default=30, help="최근 며칠의 대화 기록을 볼지 (기본 30)")
    p.add_argument("--config-dir", action="append", default=[], help="추가로 볼 Claude 설정 디렉토리")
    # 연결이 맞는지 정리됨 맥락으로 확인해 볼 때만 쓴다. 서버는 근거 필요가 아니면 받지 않는다 (D-40)
    p.add_argument("--state", default="needs_why", choices=["needs_why", "documented"], help=argparse.SUPPRESS)
    a = p.parse_args()
    if a.send and a.state != "needs_why":
        p.error("--send 는 근거 필요 맥락에만 쓸 수 있습니다")
    cfg = c.config()
    token = c.identity_token()
    if not token:
        print("gcloud ID 토큰을 받지 못했습니다 — gcloud auth login")
        return 1
    try:
        me = api_get(cfg["api"], f"/v1/my-contexts?state={a.state}", token)
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"서버 연결 실패 ({cfg['api']}) — 사내망·VPN 확인: {e}")
        return 1
    prs = me["contexts"]
    print(f"{me['github_login']} 의 {'근거 필요' if a.state == 'needs_why' else '정리됨'} 맥락 {len(prs)}건")
    if not prs:
        return 0
    dirs = config_dirs(a.config_dir)
    files = transcripts(dirs, a.days)
    print(f"대화 기록 {len(files)}개 (최근 {a.days}일, {', '.join(str(d) for d in dirs)})\n")
    found = match(prs, files, cfg["repos"])

    plan = []
    for pr in sorted(prs, key=lambda x: (x["repo"], x["number"])):
        sessions = found.get((pr["repo"], pr["number"]), [])
        label = f"{pr['repo'].split('/')[1]}#{pr['number']}"
        if not sessions:
            print(f"  -    {label:<20} {pr['title'][:50]}  (찾은 대화 없음)")
            continue
        text = build_text(sessions)
        basis = ",".join(sorted({s["basis"] for s in sessions}))
        print(f"  ✓    {label:<20} {pr['title'][:50]}  세션 {len(sessions)}개 · {basis} · {len(text):,}자")
        plan.append((pr, sessions, text))
    print(f"\n보낼 맥락 {len(plan)}건 / 근거 필요 {len(prs)}건")
    if not a.send:
        print("미리보기입니다. 보내려면 --send (make backfill-sessions SEND=1)")
        return 0
    for pr, sessions, text in plan:
        status, body = api_post(cfg["api"], "/v1/excerpts", {
            "repo": pr["repo"], "pr_number": pr["number"], "github_login": "via-token",
            "session_ref": "backfill:" + ",".join(s["session"][:8] for s in sessions), "text": text,
            "backfill": True}, token)
        ok = status == 202 and body.get("accepted")
        print(f"  {'보냄' if ok else '거절'} {pr['repo'].split('/')[1]}#{pr['number']}"
              + ("" if ok else f" — {body.get('reason', status)}"))
    print("\n에이전트가 차례로 다시 씁니다(건당 1분 안팎). 결과는 /ui 의 '내 맥락' 에서 확인하세요.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
