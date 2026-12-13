"""src 레이아웃 패키지를 설치 없이 import 하고, 테스트마다 빈 SQLite 를 준다."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from contexthub import db  # noqa: E402


@pytest.fixture()
def database(tmp_path: Path):
    conn = db.connect(tmp_path / "t.db")
    yield conn
    db.close()


@pytest.fixture(autouse=True)
def _fresh_token_cache(monkeypatch):
    """ID 토큰 검증 캐시가 테스트 사이에 새지 않게 한다."""
    from contexthub import auth

    monkeypatch.setattr(auth, "_CACHE", {})
