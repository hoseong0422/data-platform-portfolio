"""Google Docs·Slides 읽기 전용 클라이언트.

Drive `files.export` 로 본문을 텍스트(Docs 는 마크다운 우선)로 내보낸다. 기존 `drive.readonly`
스코프로 충분해 OAuth 스코프 변경·재동의가 없다. export 결과는 Google 쪽 10MB 제한이 있다.

접근 정책은 Sheets 와 같은 `access_policy.authorize_file` 을 쓴다(공유 드라이브 허용 목록 +
사용자별 예외). 모든 도구가 읽기라 action="read" 로 판정한다.
"""

import asyncio
import re

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import access_policy
import drive_files
from access_policy import DriveAccessDenied
from request_context import current_user_email
from sheets_client import GoogleSheetsClient

DEFAULT_MAX_CHARS = 100_000
HARD_MAX_CHARS = 500_000

KINDS = {
    "docs": {
        "mime": access_policy.DOCUMENT_MIME,
        "label": "Google Docs 문서",
        "id_key": "document_id",
        # 마크다운이 제목·목록·표 구조를 보존한다. 지원하지 않는 환경이면 일반 텍스트로 내려간다.
        "exports": [("text/markdown", "markdown"), ("text/plain", "text")],
    },
    "slides": {
        "mime": access_policy.PRESENTATION_MIME,
        "label": "Google Slides 프레젠테이션",
        "id_key": "presentation_id",
        "exports": [("text/plain", "text")],
    },
}

_LIST_FIELDS = "id, name, modifiedTime, webViewLink, owners, driveId"

# Docs 마크다운 export 는 본문 이미지를 data URI(base64)로 그대로 싣는다. 이미지 하나가 수십만 자라
# 텍스트 분량을 압도하고 모델 컨텍스트만 차지하므로 자리표시자로 바꾼다.
_DATA_IMAGE_RE = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+")


def strip_inline_images(text: str) -> tuple:
    """base64 이미지 data URI 를 '(이미지 생략)' 으로 바꾼다. (치환된 텍스트, 생략한 개수) 반환."""
    return _DATA_IMAGE_RE.subn("(이미지 생략)", text)


def _summarize(kind: str, f: dict) -> dict:
    return {
        KINDS[kind]["id_key"]: f.get("id"),
        "title": f.get("name"),
        "url": f.get("webViewLink"),
        "modified_time": f.get("modifiedTime"),
    }


class DocsSlidesClient:
    """Docs·Slides 목록·검색·본문 읽기. 쓰기 기능은 없다."""

    @staticmethod
    async def list_files(credentials: Credentials, kind: str, page_size: int = 20) -> dict:
        spec = KINDS[kind]

        def _call():
            service = build("drive", "v3", credentials=credentials)
            return drive_files.list_files_sync(
                service, spec["mime"], op=f"{kind}_list", fields_inner=_LIST_FIELDS, page_size=page_size,
            )

        try:
            files = await asyncio.to_thread(_call)
            return {"files": [_summarize(kind, f) for f in files]}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, f"{spec['label']} 목록 조회")

    @staticmethod
    async def search_files(
        credentials: Credentials, kind: str, name: str, exact: bool = False, content: bool = False,
    ) -> dict:
        spec = KINDS[kind]

        def _call():
            service = build("drive", "v3", credentials=credentials)
            return drive_files.list_files_sync(
                service, spec["mime"], op=f"{kind}_search", fields_inner=_LIST_FIELDS,
                page_size=20, name=name, exact=exact, content=content, truncate=False,
            )

        try:
            files = await asyncio.to_thread(_call)
            matches = [_summarize(kind, f) for f in files]
            return {"query": name, "mode": "content" if content else "title", "match_count": len(matches), "matches": matches}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, f"{spec['label']} 검색")

    @staticmethod
    async def read_text(credentials: Credentials, kind: str, file_id: str, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
        """문서 본문을 텍스트로 읽는다. max_chars 를 넘으면 앞부분만 반환하고 truncated=True."""
        spec = KINDS[kind]
        limit = max(1, min(int(max_chars or DEFAULT_MAX_CHARS), HARD_MAX_CHARS))

        def _call():
            drive = build("drive", "v3", credentials=credentials)
            access_policy.authorize_file(
                drive,
                file_id,
                action="read",
                email=current_user_email.get(),
                get_drive_id=drive_files.get_drive_id_sync,
                expected_mime=spec["mime"],
            )
            meta = drive.files().get(
                fileId=file_id, fields="id,name,mimeType,modifiedTime,webViewLink", supportsAllDrives=True,
            ).execute()
            if meta.get("mimeType") != spec["mime"]:
                return meta, None, None
            last_error = None
            for export_mime, fmt in spec["exports"]:
                try:
                    data = drive.files().export(fileId=file_id, mimeType=export_mime).execute()
                except HttpError as e:
                    status = getattr(getattr(e, "resp", None), "status", None)
                    if status == 400:  # 해당 형식 미지원 → 다음 형식 시도
                        last_error = e
                        continue
                    raise
                text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
                return meta, fmt, text
            raise last_error

        try:
            meta, fmt, text = await asyncio.to_thread(_call)
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, f"{spec['label']} 읽기")

        if fmt is None:
            return {
                "error": f"{spec['label']}가 아닙니다 (mimeType: {meta.get('mimeType')}). 문서 ID 를 확인해 주세요.",
                "_status": "error",
            }
        text, images_omitted = strip_inline_images(text)
        return {
            spec["id_key"]: meta.get("id"),
            "title": meta.get("name"),
            "url": meta.get("webViewLink"),
            "modified_time": meta.get("modifiedTime"),
            "format": fmt,
            "total_chars": len(text),
            "truncated": len(text) > limit,
            "images_omitted": images_omitted,
            "content": text[:limit],
        }
