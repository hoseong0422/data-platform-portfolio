"""client/hooks/mcp_proxy.py — stdio 메시지를 Streamable HTTP 헤더로 옮기고, 실패해도 클라이언트를 멈추지 않는다 (D-37)."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[2] / "client" / "hooks"


@pytest.fixture()
def proxy(monkeypatch):
    monkeypatch.syspath_prepend(str(HOOKS))
    spec = importlib.util.spec_from_file_location("mcp_proxy", HOOKS / "mcp_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("_common", None)


def _jwt(exp: float) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


def test_headers_mirror_body(proxy):
    msg = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
           "params": {"name": "context_search", "arguments": {"query": "Z006"},
                      "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}}
    h = proxy.headers_for(msg)
    assert h["Mcp-Method"] == "tools/call" and h["Mcp-Name"] == "context_search"
    assert h["MCP-Protocol-Version"] == "2026-07-28"
    assert "Mcp-Name" not in proxy.headers_for({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})


def test_token_cached_until_near_expiry(proxy, monkeypatch):
    import time

    issued = []
    monkeypatch.setattr(proxy.c, "identity_token", lambda: issued.append(1) or _jwt(time.time() + 3600))
    proxy.token(), proxy.token()
    assert len(issued) == 1
    proxy._token = (proxy._token[0], time.time() + 60)    # 5분 안에 만료 → 새로 받는다
    proxy.token()
    assert len(issued) == 2


def test_errors_become_jsonrpc_errors(proxy, monkeypatch, capsys):
    monkeypatch.setattr(proxy, "token", lambda force=False: "t")
    monkeypatch.setattr(proxy, "_post", lambda api, msg, tok: (401, "application/json", b'{"error":"x"}'))
    proxy.handle("https://example", {"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == 7 and "gcloud auth login" in out["error"]["message"]
    proxy.handle("https://example", {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert capsys.readouterr().out == ""                   # 알림에는 응답하지 않는다

    def boom(*a):
        raise OSError("down")
    monkeypatch.setattr(proxy, "_post", boom)
    proxy.handle("https://example", {"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
    assert "VPN" in json.loads(capsys.readouterr().out)["error"]["message"]
