"""Drive 파일 목록·검색 공통 로직 (Sheets·Docs·Slides 공용).

허용 공유 드라이브별 조회 + 예외 대상자의 이름 지정 공유 문서 병합을 한 곳에서 처리한다.
문서 종류(mimeType)만 바꿔 sheets_client / docs_slides_client 가 함께 쓴다.
"""

import json
import logging
import time

from googleapiclient.errors import HttpError

import access_policy
from drive_policy import get_drive_policy
from request_context import current_user_email

logger = logging.getLogger(__name__)

# 파일 ID → driveId 캐시 (공유 드라이브 소속 판정용, 사용자 무관한 파일 속성). 예외 판정 결과는 캐시하지 않는다.
_drive_id_cache: dict = {}
_DRIVE_ID_TTL = 300.0


def get_drive_id_sync(service_drive, file_id: str):
    """파일이 속한 공유 드라이브의 driveId 조회 (내 드라이브면 None). 캐시 사용."""
    now = time.monotonic()
    hit = _drive_id_cache.get(file_id)
    if hit and (now - hit[0]) < _DRIVE_ID_TTL:
        return hit[1]
    meta = service_drive.files().get(fileId=file_id, fields="id,driveId", supportsAllDrives=True).execute()
    drive_id = meta.get("driveId")
    _drive_id_cache[file_id] = (now, drive_id)
    return drive_id


def is_skippable_drive_error(e: HttpError) -> bool:
    """허용 드라이브 중 '그 드라이브만' 실패한 경우(멤버 아님 403 / 없음 404)인지.

    ALLOWED_DRIVE_IDS 는 조직 공통이지만 공유 드라이브 멤버십은 사용자별이라, 이런 드라이브는
    전체 호출을 실패시키지 않고 건너뛴다.
    """
    status = getattr(getattr(e, "resp", None), "status", None)
    return status in (403, 404)


def merge_exception_files(
    service, files: list, *, base_q: str, fields_inner: str, limit: int, order_by: str = "modifiedTime desc",
) -> list:
    """예외 대상자이면 공유 드라이브 밖의 이름 지정 공유 문서를 목록/검색 결과에 병합한다."""
    email = current_user_email.get()
    if access_policy.get_active_grant(email) is None:
        return files
    extra = access_policy.list_named_share_files(
        service, email, base_q=base_q, fields_inner=fields_inner, limit=limit, order_by=order_by,
    )
    seen = {f.get("id") for f in files}
    added = [f for f in extra if f.get("id") not in seen]
    access_policy.record(exception_result_count=len(added))
    return files + added


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def build_query(mime: str, name: str = None, exact: bool = False, content: bool = False) -> str:
    """검색 쿼리. content=True 이면 제목·설명·본문 전체(fullText) 검색(exact 무시)."""
    q = f"mimeType='{mime}' and trashed=false"
    if name is not None:
        safe = _escape(name)
        if content:
            q += f" and fullText contains '{safe}'"
        else:
            q += f" and name='{safe}'" if exact else f" and name contains '{safe}'"
    return q


def list_files_sync(
    service,
    mime: str,
    *,
    op: str,
    fields_inner: str,
    page_size: int = 20,
    name: str = None,
    exact: bool = False,
    content: bool = False,
    truncate: bool = True,
) -> list:
    """허용 정책에 맞게 파일 목록을 조회한다(동기, asyncio.to_thread 안에서 호출).

    - 허용 목록 미설정: 사용자 corpus 전체(기존 동작)
    - 허용 목록 설정: 허용 공유 드라이브별 조회 + 예외 대상자의 이름 지정 공유 문서 병합
    - content=True 이면 본문 검색(fullText). 정렬을 주지 않아 Drive 관련도 순을 그대로 쓴다
      (정렬과 함께 써도 오류는 없지만 본문 검색은 관련도 순이 더 유용하다 — 2026-11-04 실측).
      매칭은 단어 단위다: '빨간'·'외곽선' 은 찾지만 단어 일부('빨'·'외곽')는 못 찾는다.
    - truncate=True 이면 상위 page_size 개만 반환한다(제목 검색은 수정 시각 역순, 본문 검색은 관련도 순).
    """
    allowed, blocked = get_drive_policy()
    q = build_query(mime, name, exact, content)
    fields = f"files({fields_inner})"
    order = {} if content else {"orderBy": "modifiedTime desc"}

    if not allowed:
        res = service.files().list(q=q, pageSize=page_size, fields=fields, **order).execute()
        return res.get("files", [])

    files = []
    for did in allowed:
        if blocked and did in blocked:
            continue
        try:
            res = service.files().list(
                q=q,
                corpora="drive",
                driveId=did,
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
                pageSize=page_size,
                fields=fields,
                **order,
            ).execute()
        except HttpError as e:
            if is_skippable_drive_error(e):
                logger.warning(json.dumps({
                    "event": "drive_list_skipped",
                    "op": op,
                    "drive_id": did,
                    "status": getattr(getattr(e, "resp", None), "status", None),
                    "reason": "no_membership_or_not_found",
                }, ensure_ascii=False))
                continue
            raise
        files.extend(res.get("files", []))

    files = merge_exception_files(
        service, files, base_q=q, fields_inner=fields_inner, limit=page_size,
        order_by=None if content else "modifiedTime desc",
    )
    if not content:
        files.sort(key=lambda f: f.get("modifiedTime", ""), reverse=True)
    return files[:page_size] if truncate else files
