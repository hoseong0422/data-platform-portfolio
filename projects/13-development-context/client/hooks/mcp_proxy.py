#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""ContextHub MCP 로컬 프록시 — stdio ↔ https://<도메인>/mcp (D-37).

Claude Code(CLI·Desktop Code 탭)와 Claude Desktop 채팅은 이 스크립트를 stdio MCP 서버로 띄운다.
프록시는 받은 JSON-RPC 메시지를 서버로 POST 하면서 Google ID 토큰(gcloud)을 붙인다.

왜 HTTP 를 직접 등록하지 않나:
- Desktop 채팅의 원격 커넥터는 Anthropic 클라우드에서 요청해 사내망 전용 Cloud Armor 를 넘지 못한다.
  로컬 stdio 서버는 내 노트북에서 나가므로 사무실·VPN 이면 닿는다.
- ID 토큰은 1시간이면 만료된다. 프록시가 요청마다 만료를 보고 gcloud 로 갱신하므로 긴 세션도 끊기지 않는다.

stdio 에는 HTTP 헤더가 없으므로 Streamable HTTP 가 요구하는 헤더(MCP-Protocol-Version·Mcp-Method·Mcp-Name)는
본문에서 그대로 옮겨 적는다 (SEP-2243 — 헤더는 본문을 비춘 값이다).
표준 라이브러리만 쓴다 (CLAUDE.md 불변조건 3). 진단은 CONTEXTHUB_DEBUG=1 (stderr).
"""

from __future__ import annotations

import base64
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as c  # noqa: E402

_out = threading.Lock()
_tok_lock = threading.Lock()
_token: tuple[str, float] | None = None   # (토큰, 만료 epoch)
_version: str | None = None               # initialize 로 정해진 프로토콜 버전
_PV_META = "io.modelcontextprotocol/protocolVersion"


def _exp(token: str) -> float:
    try:
        payload = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
    except (IndexError, ValueError, KeyError):
        return time.time() + 300


def token(force: bool = False) -> str | None:
    global _token
    with _tok_lock:
        if not force and _token and _token[1] - 300 > time.time():
            return _token[0]
        t = c.identity_token()
        _token = (t, _exp(t)) if t else None
        return t


def emit(msg: dict[str, Any]) -> None:
    line = json.dumps(msg, ensure_ascii=False)
    with _out:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def headers_for(msg: dict[str, Any]) -> dict[str, str]:
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    method = msg.get("method")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if method:
        h["Mcp-Method"] = method
        name = params.get("name") or params.get("uri")
        if method in ("tools/call", "prompts/get", "resources/read") and isinstance(name, str):
            h["Mcp-Name"] = name
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    pv = meta.get(_PV_META) or _version
    if pv and method != "initialize":
        h["MCP-Protocol-Version"] = pv
    return h


def _post(api: str, msg: dict[str, Any], tok: str | None) -> tuple[int, str, bytes]:
    req = urllib.request.Request(api.rstrip("/") + "/mcp", data=json.dumps(msg).encode(), method="POST",
                                 headers=headers_for(msg))
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read()


def _replies(ctype: str, body: bytes) -> list[dict[str, Any]]:
    if not body.strip():
        return []
    if "text/event-stream" in ctype:
        out = []
        for line in body.decode("utf-8", "replace").splitlines():
            if line.startswith("data:") and line[5:].strip():
                out.append(json.loads(line[5:]))
        return out
    data = json.loads(body)
    return data if isinstance(data, list) else [data]


def _error(mid: Any, text: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": f"ContextHub: {text}"}}


def handle(api: str, msg: dict[str, Any]) -> None:
    global _version
    mid = msg.get("id")
    is_request = "method" in msg and mid is not None
    try:
        status, ctype, body = _post(api, msg, token())
        if status in (401, 403):
            status, ctype, body = _post(api, msg, token(force=True))
        if status >= 400:
            detail = body[:300].decode("utf-8", "replace")
            c.debug(f"HTTP {status}: {detail}")
            hint = {401: "gcloud auth login 필요", 403: "회사 계정만 허용"}.get(status, f"HTTP {status}")
            if is_request:
                emit(_error(mid, f"{hint} — {detail}"))
            return
        for reply in _replies(ctype, body):
            if msg.get("method") == "initialize" and isinstance(reply.get("result"), dict):
                _version = reply["result"].get("protocolVersion") or _version
            emit(reply)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        c.debug(f"연결 실패: {exc!r}")
        if is_request:
            emit(_error(mid, f"서버에 닿지 않습니다({api}) — 사내망·VPN 을 확인하세요"))
    except Exception as exc:  # noqa: BLE001 — 프록시는 죽지 않는다 (불변조건 2 의 정신)
        c.debug(f"proxy error: {exc!r}")
        if is_request:
            emit(_error(mid, f"프록시 오류 {exc!r}"))


def main() -> int:
    api = c.config()["api"]
    pool = ThreadPoolExecutor(max_workers=4)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            c.debug(f"JSON 아님: {line[:200]!r}")
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("method") == "initialize":
            handle(api, msg)          # 버전이 정해진 뒤 나머지를 보낸다
        else:
            pool.submit(handle, api, msg)
    pool.shutdown(wait=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
