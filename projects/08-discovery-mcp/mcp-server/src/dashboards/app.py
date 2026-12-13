"""Discovery Agent — MCP server entry point.

실행 (stdio 로컬 모드):
    uv run python src/dashboards/app.py
    uv run fastmcp run src/dashboards/app.py
    uv run fastmcp list src/dashboards/app.py
    uv run fastmcp call --server-spec src/dashboards/app.py --target discovery_search query=users

HTTP 멀티유저 모드는 src/server.py 참고 (uvicorn server:app --app-dir src).

Claude Desktop 등록 (~/Library/Application Support/Claude/claude_desktop_config.json):
    {
      "mcpServers": {
        "discovery": {
          "command": "uv",
          "args": ["--directory", "<mcp-servers 클론 경로>/discovery-mcp",
                   "run", "python", "src/dashboards/app.py"]
        }
      }
    }

사전 조건:
    gcloud auth application-default login
    analytics-project.data_catalog reader 권한
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from dashboards.server import mcp  # noqa: E402

# 페이지 모듈은 mcp 인스턴스 생성 후 import — 각 모듈이 @mcp.tool 로 자기 등록.
from dashboards import pages  # noqa: E402, F401


if __name__ == "__main__":
    mcp.run()
