"""접근 허용 드라이브 정책 해석.

google-sheets-mcp는 모든 Google 문서가 아니라, 허용된 공유 드라이브에 속하고
사용자가 접근 권한을 가진 spreadsheets 문서에만 접근을 허용한다.

허용/차단 드라이브 ID 목록은 다음 우선순위로 해석한다:
  1) `*_FILE` 환경변수로 지정된 파일이 존재하고 내용이 있으면 그 내용 (ConfigMap 볼륨 마운트 등 → 파드 재시작 없이 핫리로드)
  2) 그렇지 않으면 `ALLOWED_DRIVE_IDS` / `BLOCKED_DRIVE_IDS` 환경변수 값

결과는 짧은 TTL 캐시로 보관하여, 파일이 바뀌면 TTL 주기 내에 자동 반영된다.
"""

import logging
import time
from pathlib import Path

from config import settings

logger = logging.getLogger(__name__)

# (ts, allowed, blocked)
_cache = {"ts": 0.0, "allowed": frozenset(), "blocked": frozenset()}


def _parse_ids(raw: str) -> frozenset:
    """콤마/공백/줄바꿈으로 구분된 드라이브 ID 문자열을 집합으로 파싱."""
    if not raw:
        return frozenset()
    parts = raw.replace(",", " ").split()
    return frozenset(p for p in (s.strip() for s in parts) if p)


def _read_file(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def _resolve_list(env_value: str, file_path: str) -> frozenset:
    """파일이 지정되고 내용이 있으면 파일 우선, 아니면 env 값 사용."""
    if file_path:
        content = _read_file(file_path)
        if content.strip():
            return _parse_ids(content)
    return _parse_ids(env_value)


def get_drive_policy() -> tuple:
    """(allowed, blocked) frozenset 튜플 반환. TTL 캐시 적용.

    allowed, blocked 모두 비어 있으면 제한이 설정되지 않은 것(개방)으로 간주한다.
    """
    now = time.monotonic()
    if _cache["ts"] and (now - _cache["ts"]) < settings.drive_policy_cache_ttl:
        return _cache["allowed"], _cache["blocked"]

    allowed = _resolve_list(settings.allowed_drive_ids, settings.allowed_drive_ids_file)
    blocked = _resolve_list(settings.blocked_drive_ids, settings.blocked_drive_ids_file)

    if not _cache["ts"] or allowed != _cache["allowed"] or blocked != _cache["blocked"]:
        logger.info(
            '{"event":"drive_policy_loaded","allowed_count":%d,"blocked_count":%d,"restricted":%s}'
            % (len(allowed), len(blocked), "true" if (allowed or blocked) else "false")
        )
    _cache.update(ts=now, allowed=allowed, blocked=blocked)
    return allowed, blocked
