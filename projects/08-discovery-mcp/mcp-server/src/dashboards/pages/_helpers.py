"""페이지 공통 헬퍼."""
from __future__ import annotations


def short(s: str | None, n: int = 19) -> str:
    if not s:
        return "-"
    return str(s)[:n]


def join_owners(owners: list[str] | None, max_len: int = 60) -> str:
    if not owners:
        return "-"
    s = ", ".join(owners)
    return (s[: max_len - 1] + "…") if len(s) > max_len else s


# catalog_assets.metadata.owner_basis / owner_source → 화면 표기. 모르는 값은 원문 그대로 보여 준다.
_OWNER_BASIS_LABEL = {
    "table_creator": "최초 생성자",
    "latest_shard_creator": "최신 샤드 생성자",
}
_OWNER_SOURCE_LABEL = {
    "jobs": "작업 이력",
    "audit_log": "감사 로그 보정",
}


def owner_basis_label(basis: str | None, source: str | None) -> str:
    """owner 기준 표기. 예) '최초 생성자(작업 이력)'. 기준이 없으면 빈 문자열."""
    if not basis:
        return ""
    label = _OWNER_BASIS_LABEL.get(basis, basis)
    if source:
        label += f"({_OWNER_SOURCE_LABEL.get(source, source)})"
    return label


def owners_text(owners: list[str] | None, basis: str | None = None, source: str | None = None) -> str:
    """상세 화면용 owner 표기 (자르지 않음). 예) 'hong_gildong · 기준: 최초 생성자(작업 이력)'."""
    text = ", ".join(owners) if owners else "-"
    label = owner_basis_label(basis, source) if owners else ""
    return f"{text} · 기준: {label}" if label else text


def human_bytes(n: int | float | None) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} EB"
