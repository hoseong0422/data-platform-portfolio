"""SQLite 연결과 마이그레이션.

프로세스 하나(replicas: 1)가 연결 하나로 쓴다 — Socket Mode 단일 연결과 같은 이유로 단일 writer 다.
쿼리는 수 ms 이하라 이벤트 루프에서 직접 실행한다. 대신 **트랜잭션이 await 를 가로지르지 않게**
store 함수는 모두 동기 함수로 두고 안에서 시작·커밋한다 (교차 리뷰 #9: LLM 호출 중 잠금 점유 금지).
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"

_conn: sqlite3.Connection | None = None


def connect(path: Path) -> sqlite3.Connection:
    global _conn
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    # 세션 발췌를 지운 뒤 페이지에 원문이 남지 않게 한다 (교차 리뷰 #11)
    conn.execute("PRAGMA secure_delete = ON")
    _migrate(conn)
    _conn = conn
    return conn


def close() -> None:
    global _conn
    if _conn is not None:
        _conn.close()
        _conn = None


def conn() -> sqlite3.Connection:
    if _conn is None:  # pragma: no cover - 기동 순서 오류
        raise RuntimeError("database is not connected")
    return _conn


@contextlib.contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """쓰기 트랜잭션. IMMEDIATE 로 시작해 쓰기 잠금을 먼저 잡는다."""
    c = conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
    except BaseException:
        c.execute("ROLLBACK")
        raise
    else:
        c.execute("COMMIT")


def _migrate(c: sqlite3.Connection) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY)")
    applied = {r[0] for r in c.execute("SELECT version FROM schema_migrations")}
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if path.name in applied:
            continue
        log.info("applying migration %s", path.name)
        # executescript 는 자체적으로 COMMIT 하므로 BEGIN 을 스크립트 안에 넣어 원자적으로 적용한다
        c.executescript(
            "BEGIN;\n"
            + path.read_text(encoding="utf-8")
            + f"\nINSERT INTO schema_migrations (version) VALUES ('{path.name}');\nCOMMIT;"
        )
