"""
config/pii_patterns.yml → catalog_pii_patterns 테이블 sync (Q-O)

매일 DAG에서 호출. 멱등.
"""
from __future__ import annotations

import logging
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


def load_patterns(yml_path: str | Path) -> list[dict]:
    """yml의 patterns 리스트를 BQ row 형태로 변환."""
    with open(yml_path, "r", encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    raw = doc.get("patterns") or []
    rows: list[dict] = []
    for p in raw:
        if not isinstance(p, dict):
            continue
        if not p.get("name") or not p.get("regex"):
            continue
        rows.append(
            {
                "name": p["name"],
                "regex": p["regex"],
                "min_column_name_length": p.get("min_column_name_length"),
                "enabled": p.get("enabled", True),
                "description": p.get("description"),
            }
        )
    return rows
