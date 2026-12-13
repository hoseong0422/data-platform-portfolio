"""Discovery Agent 페이지 모듈 등록.

각 모듈은 import 되는 시점에 @mcp.tool(app=True) 데코레이터를 통해
dashboards.app.mcp 에 자기 자신을 등록한다.
"""
from . import (  # noqa: F401
    asset,
    changes,
    cost,
    ingestion,
    lineage,
    overview,
    pii,
    scheduled,
    search,
    staleness,
    who_uses,
)
