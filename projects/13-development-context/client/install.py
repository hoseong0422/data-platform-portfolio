#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""ContextHub 세션 발췌 hook 을 **사용자 루트 Claude 설정**에 설치·점검·제거한다 (D-32).

레포마다 설치하지 않는다. 한 번 설치하면 어느 레포에서 작업하든 대상 레포(airflow-dags·platform-repo·
mcp-servers·agent-tools)의 PR 을 `gh pr create` 로 만들 때만 그 PR 구간의 대화 발췌를 보낸다. 설치가 곧 개인 opt-in 이다.

같이 MCP 조회도 등록한다 (D-37). Claude Code(사용자 범위)와 Claude Desktop 채팅 모두 로컬 stdio 프록시
(hooks/mcp_proxy.py)를 띄우고, 프록시가 gcloud ID 토큰을 붙여 도메인 /mcp 로 보낸다. port-forward 가 필요 없다.

    uv run --script client/install.py            # 설치 (기존 설정과 머지, 백업 생성)
    uv run --script client/install.py --check    # gcloud 토큰·서버 매핑·설치 상태 점검
    uv run --script client/install.py --uninstall

Claude 설정 위치: $CLAUDE_CONFIG_DIR 가 있으면 그곳, 없으면 ~/.claude. --config-dir 로 지정할 수 있다
(Orca 프로필처럼 설정 디렉토리가 여러 개면 각각 설치한다).
hook 파일·설정·상태는 ~/.config/contexthub/ 에 둔다.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SRC = Path(__file__).resolve().parent / "hooks"
HOME = Path(os.environ.get("CONTEXTHUB_HOME", Path.home() / ".config" / "contexthub"))
API = "https://contexthub.data.prd.example.com"
REPOS = ["example-org/airflow-dags", "example-org/platform", "example-org/mcp-servers",
         "example-org/agent-tools"]
MARK = "contexthub"
MCP_NAME = "contexthub"
DESKTOP_CONFIG = Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
_PV = "2026-07-28"


def claude_dir(arg: str | None) -> Path:
    if arg:
        return Path(arg).expanduser()
    return Path(os.environ["CLAUDE_CONFIG_DIR"]) if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude"


def load(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except ValueError:
        sys.exit(f"{path} 를 파싱할 수 없습니다. 직접 확인해 주세요.")


def save(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(f"{path.name}.contexthub-bak-{time.strftime('%Y%m%d%H%M%S')}")
        shutil.copy2(path, backup)
        print(f"  백업: {backup}")
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def is_ours(entry: dict[str, Any]) -> bool:
    return any(MARK in str(h.get("command", "")).lower() for h in entry.get("hooks", []))


def strip(settings: dict[str, Any]) -> bool:
    hooks = settings.get("hooks", {})
    changed = False
    for event in list(hooks):
        kept = [e for e in hooks[event] if not is_ours(e)]
        changed |= len(kept) != len(hooks[event])
        hooks[event] = kept
        if not kept:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)
    return changed


def proxy_server(uv: str) -> dict[str, Any]:
    """Desktop 앱이 띄우는 프로세스는 셸 PATH 가 없으므로 uv·스크립트 모두 절대 경로로 적는다."""
    return {"type": "stdio", "command": uv, "args": ["run", "--script", str(HOME / "hooks" / "mcp_proxy.py")], "env": {}}


def _claude_env(cdir: Path) -> dict[str, str]:
    """`claude mcp` 가 같은 설정 디렉토리(Orca 프로필 등)를 보게 한다. ~/.claude 면 기본 위치(~/.claude.json)."""
    env = dict(os.environ)
    if cdir.resolve() == (Path.home() / ".claude").resolve():
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = str(cdir)
    return env


def register_code(cdir: Path, uv: str) -> bool:
    claude = shutil.which("claude")
    if not claude:
        print("  [건너뜀] claude CLI 가 PATH 에 없어 Claude Code MCP 를 등록하지 못했습니다")
        return False
    env = _claude_env(cdir)
    subprocess.run([claude, "mcp", "remove", MCP_NAME, "-s", "user"], env=env, capture_output=True, text=True)
    out = subprocess.run([claude, "mcp", "add-json", MCP_NAME, json.dumps(proxy_server(uv)), "-s", "user"],
                         env=env, capture_output=True, text=True)
    if out.returncode != 0:
        print(f"  [실패] Claude Code MCP 등록: {(out.stderr or out.stdout).strip()[:300]}")
        return False
    print(f"  Claude Code MCP: {MCP_NAME} (사용자 범위)")
    return True


def unregister_code(cdir: Path) -> None:
    if claude := shutil.which("claude"):
        subprocess.run([claude, "mcp", "remove", MCP_NAME, "-s", "user"], env=_claude_env(cdir),
                       capture_output=True, text=True)


def register_desktop(uv: str) -> bool:
    if not DESKTOP_CONFIG.parent.is_dir():
        return False
    cfg = load(DESKTOP_CONFIG)
    entry = proxy_server(uv)
    entry.pop("type")                       # Desktop 설정 형식은 command·args·env
    cfg.setdefault("mcpServers", {})[MCP_NAME] = entry
    save(DESKTOP_CONFIG, cfg)
    print(f"  Claude Desktop MCP: {DESKTOP_CONFIG} (Desktop 을 재시작해야 반영됩니다)")
    return True


def unregister_desktop() -> None:
    if DESKTOP_CONFIG.is_file():
        cfg = load(DESKTOP_CONFIG)
        if cfg.get("mcpServers", {}).pop(MCP_NAME, None) is not None:
            save(DESKTOP_CONFIG, cfg)


def install(cdir: Path, api: str) -> None:
    # hook 을 사용자 디렉토리로 복사한다 — 레포 클론 위치가 바뀌어도 hook 이 깨지지 않게
    dst = HOME / "hooks"
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(SRC, dst, ignore=shutil.ignore_patterns("__pycache__"))
    (HOME / "config.json").write_text(
        json.dumps({"api": api, "github_host": "github.com", "repos": REPOS, "gcloud": shutil.which("gcloud") or "gcloud"},
                   indent=2) + "\n", encoding="utf-8")
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    sp = cdir / "settings.json"
    settings = load(sp)
    strip(settings)
    settings.setdefault("hooks", {}).setdefault("PostToolUse", []).append({
        "matcher": "Bash",
        # CONTEXTHUB_HOOK=1 은 표식이다 — 설치 경로와 상관없이 재설치·제거 때 우리 항목을 찾는다
        "hooks": [{"type": "command", "command": f'CONTEXTHUB_HOOK=1 "{uv}" run --script "{dst / "post_tool_use.py"}"',
                   "timeout": 20}],
    })
    save(sp, settings)
    print(f"설치했습니다\n  Claude 설정: {sp}\n  hook·설정: {HOME}\n  서버: {api}")
    register_code(cdir, uv)
    register_desktop(uv)
    print("대상 레포 PR 을 `gh pr create` 로 만들 때 세션 발췌가 전송됩니다. 잠시 끄려면 CONTEXTHUB_EXCERPT=0")
    print("맥락 조회: 새 Claude 세션에서 contexthub MCP 의 context_search 등을 씁니다 (사내망·VPN 필요)")


def uninstall(cdir: Path) -> None:
    sp = cdir / "settings.json"
    settings = load(sp)
    if strip(settings):
        save(sp, settings)
    unregister_code(cdir)
    unregister_desktop()
    shutil.rmtree(HOME / "hooks", ignore_errors=True)
    (HOME / "config.json").unlink(missing_ok=True)
    print(f"제거했습니다: {sp} 의 contexthub hook, Claude Code·Desktop 의 {MCP_NAME} MCP, {HOME}/hooks")


def check(cdir: Path, api: str) -> int:
    ok = True
    sp = cdir / "settings.json"
    installed = any(is_ours(e) for e in load(sp).get("hooks", {}).get("PostToolUse", []))
    print(f"[{'OK' if installed else '--'}] hook 설치: {sp}")
    ok &= installed
    out = subprocess.run(["gcloud", "auth", "print-identity-token"], capture_output=True, text=True)
    token = out.stdout.strip() if out.returncode == 0 else ""
    print(f"[{'OK' if token else 'NG'}] gcloud ID 토큰" + ("" if token else " — gcloud auth login 필요"))
    ok &= bool(token)
    if token:
        req = urllib.request.Request(api.rstrip("/") + "/v1/whoami", headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                print(f"[OK] 서버 인증: GitHub 로그인 {json.load(r)['github_login']}")
        except urllib.error.HTTPError as e:
            print(f"[NG] 서버 인증 HTTP {e.code}: {e.read()[:200].decode(errors='replace')}")
            ok = False
        except (urllib.error.URLError, OSError) as e:
            print(f"[NG] 서버 연결 실패 ({api}) — 사내망·VPN 확인: {e}")
            ok = False
    print(f"[{'OK' if shutil.which('gh') else 'NG'}] gh CLI (PR 생성 명령)")
    ok &= check_mcp(cdir, api, token)
    return 0 if ok else 1


def check_mcp(cdir: Path, api: str, token: str) -> bool:
    ok = True
    if claude := shutil.which("claude"):
        out = subprocess.run([claude, "mcp", "get", MCP_NAME], env=_claude_env(cdir), capture_output=True, text=True)
        reg = out.returncode == 0 and "mcp_proxy.py" in out.stdout
        print(f"[{'OK' if reg else 'NG'}] Claude Code MCP 등록" + ("" if reg else " — make hook-install 다시 실행"))
        ok &= reg
    if DESKTOP_CONFIG.is_file():
        reg = MCP_NAME in load(DESKTOP_CONFIG).get("mcpServers", {})
        print(f"[{'OK' if reg else '--'}] Claude Desktop MCP 등록")
    if not token:
        return False
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
            "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": _PV,
                                 "io.modelcontextprotocol/clientCapabilities": {}}}}
    req = urllib.request.Request(api.rstrip("/") + "/mcp", data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": _PV, "Mcp-Method": "tools/list"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            tools = [t["name"] for t in json.load(r)["result"]["tools"]]
            print(f"[OK] MCP 조회: 도구 {len(tools)}개 ({', '.join(tools)})")
    except urllib.error.HTTPError as e:
        print(f"[NG] MCP 조회 HTTP {e.code}: {e.read()[:200].decode(errors='replace')}")
        ok = False
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        print(f"[NG] MCP 조회 실패: {e!r}")
        ok = False
    return ok


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", help="Claude 설정 디렉토리 (기본: $CLAUDE_CONFIG_DIR 또는 ~/.claude)")
    p.add_argument("--api", default=API)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true")
    g.add_argument("--uninstall", action="store_true")
    a = p.parse_args()
    cdir = claude_dir(a.config_dir)
    if a.check:
        return check(cdir, a.api)
    if a.uninstall:
        uninstall(cdir)
        return 0
    install(cdir, a.api)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
