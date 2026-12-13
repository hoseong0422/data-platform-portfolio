"""Embulk custom_query → 실제 MySQL source 테이블 리졸브 (Q-Y 구현 #4, 선택지1).

embulk config 의 source_table 은 custom_query 태스크일 때 실제 테이블이 아니라
잡 라벨인 경우가 있다 (예: source_table='user_infos_backup' 인데 쿼리는
`SELECT ... FROM app_users`). 이 모듈은 custom_query 를 파싱해 진짜 FROM 테이블을
찾아내 컬럼 lineage 의 src 자산을 실제 테이블로 연결한다.

핵심:
  - Embulk 쿼리에는 Jinja 템플릿(`{{ ... }}`)이 섞여 있어 그대로는 SQL 파싱 불가 →
    파싱 전에 토큰으로 중화한다.
  - dialect='mysql' 로 sqlglot 파싱 후 첫 FROM 테이블을 실제 source 로 본다.
  - 파싱 실패 시 원래 source_table 로 폴백 (lineage 누락보다 보수적 연결 우선).
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

_JINJA_EXPR = re.compile(r"\{\{.*?\}\}", re.S)   # {{ ... }}
_JINJA_STMT = re.compile(r"\{%.*?%\}", re.S)     # {% ... %}


def strip_jinja(query: str) -> str:
    """Jinja 템플릿을 SQL 파서가 받아들이는 토큰으로 중화.

    템플릿은 보통 `'{{ ... }}'` 처럼 이미 따옴표 안에 있으므로 bareword 토큰으로 치환하면
    `'JINJA'` 같은 정상 문자열 리터럴이 된다 (따옴표를 또 붙이면 `''JINJA''` 로 깨짐)."""
    q = _JINJA_EXPR.sub("JINJA", query)
    q = _JINJA_STMT.sub(" ", q)
    return q


def resolve_source_table(source_table: str, custom_query: str | None) -> str:
    """custom_query 가 있으면 첫 FROM 테이블을, 없으면 source_table 을 그대로 반환.

    반환값은 테이블 '이름'만 (db/schema 한정자 제거) — asset_id 는
    mysql:{db_alias}.{table} 규칙이라 한정자가 불필요.
    """
    if not custom_query:
        return source_table
    try:
        import sqlglot
        from sqlglot import exp

        tree = sqlglot.parse_one(strip_jinja(custom_query), dialect="mysql")
        if tree is None:
            return source_table
        # 최상위 SELECT 의 FROM 테이블 우선 (서브쿼리/JOIN 보다 메인 source)
        select = tree.find(exp.Select)
        if select is not None:
            frm = select.args.get("from")
            if frm is not None:
                tbl = frm.find(exp.Table)
                if tbl is not None and tbl.name:
                    return tbl.name
        # 폴백: 트리 내 첫 테이블
        tbl = tree.find(exp.Table)
        if tbl is not None and tbl.name:
            return tbl.name
    except Exception as e:  # 파싱 실패는 폴백 (보수적)
        logger.warning("custom_query 파싱 실패 (source_table=%s): %s", source_table, e)
    return source_table


def resolve_dst_table(target_table: str) -> tuple[str, bool]:
    """타겟 테이블명 정규화. Jinja 가 있으면 날짜 샤딩으로 보고 `_*` 그룹명으로 환원.

    Returns:
        (resolved_table, is_sharded)
        - 일반: (target_table, False)
        - 샤딩: ('prefix_*', True)   예: 'foo_{{ ds_nodash }}' → ('foo_*', True)
    """
    if "{{" not in target_table and "{%" not in target_table:
        return target_table, False
    resolved = _JINJA_EXPR.sub("*", target_table)
    resolved = _JINJA_STMT.sub("*", resolved)
    # 연속 '*' 및 '_*_*' 류 정리 → 단일 '*' 로
    resolved = re.sub(r"\*+", "*", resolved)
    return resolved, True
