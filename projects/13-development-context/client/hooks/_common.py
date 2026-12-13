"""hook 공통 — 표준 라이브러리만 쓴다 (CLAUDE.md 불변조건 3).

ContextHub 장애가 코딩을 막아서는 안 된다(불변조건 2). 모든 함수는 실패하면 None/기본값을 돌려주고
hook 은 항상 exit 0 한다. 진단이 필요하면 CONTEXTHUB_DEBUG=1.

설정·상태는 사용자 단위로 ~/.config/contexthub/ 에 둔다 (client/install.py 가 만든다, D-32).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HOME = Path(os.environ.get("CONTEXTHUB_HOME", Path.home() / ".config" / "contexthub"))
DEFAULTS: dict[str, Any] = {
    "api": "https://contexthub.data.prd.example.com",
    "github_host": "github.com",
    "repos": ["example-org/airflow-dags", "example-org/platform", "example-org/mcp-servers",
              "example-org/agent-tools"],
}


def debug(msg: str) -> None:
    if os.environ.get("CONTEXTHUB_DEBUG"):
        print(f"[contexthub] {msg}", file=sys.stderr)


def bail(exc: BaseException) -> None:
    debug(f"hook error: {exc!r}")
    sys.exit(0)


def read_hook_input() -> dict[str, Any]:
    try:
        return json.load(sys.stdin)
    except ValueError:
        return {}


def config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads((HOME / "config.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    if os.environ.get("CONTEXTHUB_API"):
        cfg["api"] = os.environ["CONTEXTHUB_API"]
    return cfg


def paused() -> bool:
    """설치했다면 발췌 전송에 동의한 것이다(개인 opt-in, D-32). 잠시 끄려면 CONTEXTHUB_EXCERPT=0."""
    return os.environ.get("CONTEXTHUB_EXCERPT") == "0"


def state_path(name: str) -> Path:
    d = HOME / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d / name


def identity_token() -> str | None:
    """서버가 요청자를 확인하는 Google ID 토큰 (D-31). gcloud 가 만료 전 토큰을 알아서 갱신한다."""
    try:
        # Desktop 앱이 띄운 프로세스는 셸 PATH 를 물려받지 못한다 — 설치 때 적어 둔 절대 경로를 먼저 쓴다
        gcloud = config().get("gcloud") or "gcloud"
        out = subprocess.run([gcloud, "auth", "print-identity-token"], capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
        debug(f"gcloud 토큰 발급 실패: {out.stderr.strip()[:200]}")
    except (OSError, subprocess.SubprocessError) as exc:
        debug(f"gcloud 실행 실패: {exc!r}")
    return None


def post_json(api: str, path: str, payload: Any, token: str | None, timeout: float = 5.0) -> int | None:
    req = urllib.request.Request(api.rstrip("/") + path, data=json.dumps(payload).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        debug(f"HTTP {exc.code}: {exc.read()[:200]!r}")
        return exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        debug(f"연결 실패: {exc!r}")
        return None
