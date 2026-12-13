import asyncio
import json
import logging
import re

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from access_policy import DriveAccessDenied  # noqa: F401  (기존 import 경로 호환)
import access_policy
import drive_files
from drive_policy import get_drive_policy
from request_context import current_user_email

logger = logging.getLogger(__name__)



class GoogleSheetsClient:
    """Google Sheets/Drive API 래퍼. 모든 메서드는 사용자 credentials를 기반으로 동작.

    접근 정책: 허용된 공유 드라이브(ALLOWED_DRIVE_IDS)에 속하고 사용자가 권한을 가진
    spreadsheets 문서에만 접근을 허용한다. ID 기반 도구는 작업 전 `_assert_allowed_sync`로 검증하고,
    list/search는 허용 드라이브로 쿼리를 한정한다.
    """

    # ------------------------------------------------------------------
    # 접근 허용 정책 (공유 드라이브 제한)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_drive_id_sync(service_drive, spreadsheet_id: str):
        """문서가 속한 공유 드라이브의 driveId (내 드라이브면 None). drive_files 캐시 공유."""
        return drive_files.get_drive_id_sync(service_drive, spreadsheet_id)

    @staticmethod
    def _assert_allowed_sync(credentials: Credentials, spreadsheet_id: str, action: str = "update") -> None:
        """접근 정책 판정(access_policy.authorize_file). 위반 시 DriveAccessDenied.

        action 은 감사 분류(server.TOOL_ACTION)와 같은 값. "read" 일 때만 사용자 예외 경로가 적용되고,
        기본값은 쓰기 쪽("update")이라 호출부가 action 을 빠뜨려도 예외가 넓어지지 않는다.
        """
        service_drive = build("drive", "v3", credentials=credentials)
        access_policy.authorize_file(
            service_drive,
            spreadsheet_id,
            action=action,
            email=current_user_email.get(),
            get_drive_id=GoogleSheetsClient._get_drive_id_sync,
        )

    # ------------------------------------------------------------------
    # 내부 헬퍼 (A1 표기 ↔ GridRange 변환, 색상 변환 등)
    # ------------------------------------------------------------------

    @staticmethod
    def _col_letter_to_index(letters: str) -> int:
        """열 문자(A, B, ..., AA)를 0-기반 인덱스로 변환."""
        idx = 0
        for ch in letters.upper():
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
        return idx - 1

    @staticmethod
    def _hex_to_rgb(hex_color: str) -> dict:
        """'#f1f3f4' 형태의 hex 색상을 Sheets API의 RGB(0~1) 객체로 변환."""
        h = hex_color.lstrip("#")
        if len(h) != 6:
            raise ValueError(f"잘못된 색상 형식입니다: '{hex_color}' (예: '#f1f3f4')")
        return {
            "red": int(h[0:2], 16) / 255,
            "green": int(h[2:4], 16) / 255,
            "blue": int(h[4:6], 16) / 255,
        }

    @staticmethod
    def _parse_a1_range(a1: str) -> tuple:
        """'Sheet1!A1:D10' 형태의 A1 표기를 (시트이름, GridRange 일부) 로 파싱.

        시트이름이 없으면 None, 행/열이 생략되면(예: 'A:D') 해당 인덱스도 생략된다.
        """
        sheet_name = None
        cell_part = a1
        if "!" in a1:
            sheet_name, cell_part = a1.split("!", 1)
            sheet_name = sheet_name.strip().strip("'")

        parts = cell_part.split(":")
        start = parts[0]
        end = parts[1] if len(parts) > 1 else parts[0]

        sc = re.match(r"^([A-Za-z]+)?(\d+)?$", start.strip())
        ec = re.match(r"^([A-Za-z]+)?(\d+)?$", end.strip())
        if not sc or not ec:
            raise ValueError(f"잘못된 범위 형식입니다: '{a1}' (예: 'Sheet1!A1:D10')")

        grid: dict = {}
        if sc.group(1):
            grid["startColumnIndex"] = GoogleSheetsClient._col_letter_to_index(sc.group(1))
        if sc.group(2):
            grid["startRowIndex"] = int(sc.group(2)) - 1
        if ec.group(1):
            grid["endColumnIndex"] = GoogleSheetsClient._col_letter_to_index(ec.group(1)) + 1
        if ec.group(2):
            grid["endRowIndex"] = int(ec.group(2))
        return sheet_name, grid

    @staticmethod
    def _sheet_id_map(service, spreadsheet_id: str) -> dict:
        """sheet 제목 → sheetId 매핑과 첫 번째 sheet id를 반환."""
        meta = service.spreadsheets().get(
            spreadsheetId=spreadsheet_id, fields="sheets.properties(sheetId,title,index)"
        ).execute()
        sheets = meta.get("sheets", [])
        if not sheets:
            raise ValueError("spreadsheets 문서에 sheet가 없습니다.")
        name_to_id = {s["properties"]["title"]: s["properties"]["sheetId"] for s in sheets}
        first_id = sheets[0]["properties"]["sheetId"]
        return {"map": name_to_id, "first": first_id}

    @staticmethod
    def _resolve_grid_range(service, spreadsheet_id: str, a1: str) -> dict:
        """A1 표기를 sheetId가 포함된 완전한 GridRange로 변환."""
        sheet_name, grid = GoogleSheetsClient._parse_a1_range(a1)
        ids = GoogleSheetsClient._sheet_id_map(service, spreadsheet_id)
        if sheet_name:
            if sheet_name not in ids["map"]:
                raise ValueError(f"sheet '{sheet_name}'를 찾을 수 없습니다.")
            grid["sheetId"] = ids["map"][sheet_name]
        else:
            grid["sheetId"] = ids["first"]
        return grid

    @staticmethod
    def _resolve_sheet_id(service, spreadsheet_id: str, sheet: str) -> int:
        """sheet 이름을 sheetId로 변환."""
        ids = GoogleSheetsClient._sheet_id_map(service, spreadsheet_id)
        if sheet not in ids["map"]:
            raise ValueError(f"sheet '{sheet}'를 찾을 수 없습니다.")
        return ids["map"][sheet]

    @staticmethod
    def _handle_error(e: HttpError, operation: str) -> dict:
        status = e.resp.status
        reason = e._get_reason() if hasattr(e, "_get_reason") else str(e)

        # Google이 알려주는 구조화된 사유(status/reason)를 추출 — 403의 진짜 원인 구분용
        google_status = ""
        try:
            err = json.loads(e.content.decode("utf-8")).get("error", {})
            google_status = err.get("status", "")
            details = err.get("errors", [{}])
            google_reason = details[0].get("reason", "") if details else ""
        except Exception:
            google_reason = ""

        # 실제 사유는 항상 로그에 남겨 추측 없이 디버깅 가능하도록
        logger.error(json.dumps({
            "event": "google_api_error",
            "operation": operation,
            "http_status": status,
            "google_status": google_status,
            "google_reason": google_reason,
            "reason": reason,
        }, ensure_ascii=False))

        if status == 403:
            # Drive/Sheets API 자체가 비활성화된 경우와 권한 부족을 구분
            if "SERVICE_DISABLED" in google_status or google_reason in ("accessNotConfigured", "SERVICE_DISABLED"):
                msg = (
                    f"'{operation}'에 필요한 Google API가 프로젝트에서 비활성화되어 있습니다. "
                    f"GCP Console > APIs & Services에서 해당 API(예: Google Drive API)를 활성화해 주세요. "
                    f"(상세: {reason})"
                )
            else:
                msg = f"권한이 없습니다. '{operation}'에 대한 접근 권한을 확인해 주세요. (상세: {reason})"
        elif status == 404:
            msg = f"리소스를 찾을 수 없습니다. 문서 ID 또는 범위를 확인해 주세요."
        elif status == 429:
            msg = f"API 요청 한도를 초과했습니다. 잠시 후 다시 시도해 주세요."
        else:
            msg = f"'{operation}' 중 오류가 발생했습니다 (HTTP {status}): {reason}"
        # _status는 감사 로깅용 내부 마커 — server._audit_result()가 제거 후 로깅
        return {"error": msg, "_status": "error"}

    @staticmethod
    async def list_spreadsheets(credentials: Credentials, page_size: int = 20) -> dict:
        """허용된 공유 드라이브 내 spreadsheets 문서 목록 조회.

        정책이 설정되어 있으면 허용 드라이브로 쿼리를 한정하고, 미설정이면 사용자 접근 가능 전체를 조회한다.
        """
        def _call():
            service = build("drive", "v3", credentials=credentials)
            return drive_files.list_files_sync(
                service, access_policy.SPREADSHEET_MIME, op="list_spreadsheets",
                fields_inner="id, name, modifiedTime, owners, driveId", page_size=page_size,
            )

        try:
            files = await asyncio.to_thread(_call)
            return {"spreadsheets": files}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "spreadsheets 문서 목록 조회")

    @staticmethod
    async def get_spreadsheets_metadata(credentials: Credentials, spreadsheet_id: str) -> dict:
        """spreadsheets 문서 메타데이터 및 sheet 목록 조회."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id, action="read")
            service = build("sheets", "v4", credentials=credentials)
            return service.spreadsheets().get(
                spreadsheetId=spreadsheet_id,
                fields="spreadsheetId,properties.title,sheets.properties",
            ).execute()

        try:
            result = await asyncio.to_thread(_call)
            sheets = []
            for s in result.get("sheets", []):
                props = s.get("properties", {})
                grid = props.get("gridProperties", {})
                sheets.append({
                    "sheet_id": props.get("sheetId"),
                    "title": props.get("title"),
                    "row_count": grid.get("rowCount"),
                    "column_count": grid.get("columnCount"),
                })
            return {
                "spreadsheet_id": result.get("spreadsheetId"),
                "title": result.get("properties", {}).get("title"),
                "sheets": sheets,
            }
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "spreadsheets 문서 정보 조회")

    @staticmethod
    async def read_sheet(credentials: Credentials, spreadsheet_id: str, range: str) -> dict:
        """특정 sheet의 셀 범위 데이터 읽기."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id, action="read")
            service = build("sheets", "v4", credentials=credentials)
            return service.spreadsheets().values().get(
                spreadsheetId=spreadsheet_id,
                range=range,
            ).execute()

        try:
            result = await asyncio.to_thread(_call)
            return {
                "range": result.get("range"),
                "values": result.get("values", []),
            }
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "sheet 데이터 읽기")

    @staticmethod
    async def write_sheet(credentials: Credentials, spreadsheet_id: str, range: str, values: list) -> dict:
        """특정 sheet의 셀 범위에 데이터 쓰기."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            return service.spreadsheets().values().update(
                spreadsheetId=spreadsheet_id,
                range=range,
                valueInputOption="USER_ENTERED",
                body={"values": values},
            ).execute()

        try:
            result = await asyncio.to_thread(_call)
            return {
                "updated_range": result.get("updatedRange"),
                "updated_rows": result.get("updatedRows"),
                "updated_columns": result.get("updatedColumns"),
                "updated_cells": result.get("updatedCells"),
            }
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "sheet 데이터 쓰기")

    @staticmethod
    async def append_rows(credentials: Credentials, spreadsheet_id: str, range: str, values: list) -> dict:
        """sheet 마지막 행 뒤에 데이터 추가."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            return service.spreadsheets().values().append(
                spreadsheetId=spreadsheet_id,
                range=range,
                valueInputOption="USER_ENTERED",
                insertDataOption="INSERT_ROWS",
                body={"values": values},
            ).execute()

        try:
            result = await asyncio.to_thread(_call)
            updates = result.get("updates", {})
            return {
                "updated_range": updates.get("updatedRange"),
                "updated_rows": updates.get("updatedRows"),
                "updated_columns": updates.get("updatedColumns"),
                "updated_cells": updates.get("updatedCells"),
            }
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "행 추가")

    @staticmethod
    async def clear_range(credentials: Credentials, spreadsheet_id: str, range: str) -> dict:
        """특정 셀 범위 데이터 삭제."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            return service.spreadsheets().values().clear(
                spreadsheetId=spreadsheet_id,
                range=range,
                body={},
            ).execute()

        try:
            result = await asyncio.to_thread(_call)
            return {"cleared_range": result.get("clearedRange")}
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "범위 삭제")

    @staticmethod
    async def create_spreadsheets_document(credentials: Credentials, title: str, drive_id: str = "") -> dict:
        """새 spreadsheets 문서 생성.

        정책(ALLOWED_DRIVE_IDS)이 설정된 경우, 생성 위치를 허용된 공유 드라이브로 강제한다.
        - drive_id 지정 시: 허용 목록에 있어야 함
        - 미지정 + 허용 드라이브 1개: 그 드라이브에 생성
        - 미지정 + 허용 드라이브 여러 개: drive_id를 명시하도록 요구
        정책 미설정이면 기존처럼 사용자의 내 드라이브에 생성한다.
        """
        allowed, blocked = get_drive_policy()

        def _call():
            if allowed:
                target = drive_id or ""
                if not target:
                    if len(allowed) == 1:
                        target = next(iter(allowed))
                    else:
                        raise DriveAccessDenied(
                            "허용된 공유 드라이브가 여러 개입니다. drive_id로 생성할 드라이브를 지정해 주세요. "
                            f"(허용: {', '.join(sorted(allowed))})"
                        )
                if target not in allowed or (blocked and target in blocked):
                    raise DriveAccessDenied("허용되지 않은 공유 드라이브에는 spreadsheets 문서를 생성할 수 없습니다.")
                drive = build("drive", "v3", credentials=credentials)
                created = drive.files().create(
                    body={
                        "name": title,
                        "mimeType": "application/vnd.google-apps.spreadsheet",
                        "parents": [target],
                    },
                    fields="id, name, webViewLink",
                    supportsAllDrives=True,
                ).execute()
                return {
                    "spreadsheet_id": created.get("id"),
                    "spreadsheet_url": created.get("webViewLink"),
                    "title": created.get("name"),
                    "drive_id": target,
                }
            # 정책 미설정 → 기존 동작 (내 드라이브)
            service = build("sheets", "v4", credentials=credentials)
            result = service.spreadsheets().create(
                body={"properties": {"title": title}},
                fields="spreadsheetId,spreadsheetUrl,properties.title",
            ).execute()
            return {
                "spreadsheet_id": result.get("spreadsheetId"),
                "spreadsheet_url": result.get("spreadsheetUrl"),
                "title": result.get("properties", {}).get("title"),
            }

        try:
            return await asyncio.to_thread(_call)
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "spreadsheets 문서 생성")

    @staticmethod
    async def add_sheet(credentials: Credentials, spreadsheet_id: str, title: str) -> dict:
        """기존 spreadsheets 문서에 새 sheet 추가."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            return service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={
                    "requests": [
                        {"addSheet": {"properties": {"title": title}}}
                    ]
                },
            ).execute()

        try:
            result = await asyncio.to_thread(_call)
            replies = result.get("replies", [{}])
            sheet_props = replies[0].get("addSheet", {}).get("properties", {})
            return {
                "sheet_id": sheet_props.get("sheetId"),
                "title": sheet_props.get("title"),
            }
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "sheet 추가")

    @staticmethod
    async def search_spreadsheets(credentials: Credentials, name: str, exact: bool = False, content: bool = False) -> dict:
        """spreadsheets 문서 이름으로 검색하여 ID/URL 등을 반환.

        exact=False(기본)이면 이름에 name이 포함된 문서를 모두 찾고,
        exact=True이면 이름이 정확히 일치하는 문서만 찾는다.
        content=True이면 이름 대신 제목·본문 전체(fullText)에서 찾는다(exact 무시, 관련도 순).
        """

        def _call():
            service = build("drive", "v3", credentials=credentials)
            return drive_files.list_files_sync(
                service, access_policy.SPREADSHEET_MIME, op="search_spreadsheets",
                fields_inner="id, name, modifiedTime, webViewLink, owners, driveId",
                page_size=20, name=name, exact=exact, content=content, truncate=False,
            )

        try:
            files = await asyncio.to_thread(_call)
            matches = [
                {
                    "spreadsheet_id": f.get("id"),
                    "title": f.get("name"),
                    "url": f.get("webViewLink"),
                    "modified_time": f.get("modifiedTime"),
                }
                for f in files
            ]
            return {"query": name, "mode": "content" if content else "title", "match_count": len(matches), "matches": matches}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "spreadsheets 문서 검색")

    @staticmethod
    async def format_header(
        credentials: Credentials,
        spreadsheet_id: str,
        range: str,
        bold: bool = True,
        background: str = "#f1f3f4",
        freeze: bool = True,
    ) -> dict:
        """헤더 행에 볼드/배경색을 적용하고 선택적으로 행을 고정."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            grid = GoogleSheetsClient._resolve_grid_range(service, spreadsheet_id, range)
            requests = [
                {
                    "repeatCell": {
                        "range": grid,
                        "cell": {
                            "userEnteredFormat": {
                                "textFormat": {"bold": bold},
                                "backgroundColor": GoogleSheetsClient._hex_to_rgb(background),
                            }
                        },
                        "fields": "userEnteredFormat(textFormat,backgroundColor)",
                    }
                }
            ]
            if freeze:
                frozen = grid.get("endRowIndex", 1)
                requests.append({
                    "updateSheetProperties": {
                        "properties": {
                            "sheetId": grid["sheetId"],
                            "gridProperties": {"frozenRowCount": frozen},
                        },
                        "fields": "gridProperties.frozenRowCount",
                    }
                })
            return service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ).execute()

        try:
            await asyncio.to_thread(_call)
            return {"status": "ok", "range": range, "bold": bold, "background": background, "frozen": freeze}
        except (HttpError, ValueError) as e:
            if isinstance(e, DriveAccessDenied):
                return {"error": str(e), "_status": "denied"}
            if isinstance(e, ValueError):
                return {"error": str(e), "_status": "error"}
            return GoogleSheetsClient._handle_error(e, "헤더 서식 적용")

    @staticmethod
    async def set_dropdown(
        credentials: Credentials,
        spreadsheet_id: str,
        range: str,
        values: list,
        strict: bool = True,
    ) -> dict:
        """범위에 드롭다운(목록 데이터 유효성 검사)을 설정."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            grid = GoogleSheetsClient._resolve_grid_range(service, spreadsheet_id, range)
            requests = [
                {
                    "setDataValidation": {
                        "range": grid,
                        "rule": {
                            "condition": {
                                "type": "ONE_OF_LIST",
                                "values": [{"userEnteredValue": str(v)} for v in values],
                            },
                            "strict": strict,
                            "showCustomUi": True,
                        },
                    }
                }
            ]
            return service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ).execute()

        try:
            await asyncio.to_thread(_call)
            return {"status": "ok", "range": range, "values": values, "strict": strict}
        except (HttpError, ValueError) as e:
            if isinstance(e, DriveAccessDenied):
                return {"error": str(e), "_status": "denied"}
            if isinstance(e, ValueError):
                return {"error": str(e), "_status": "error"}
            return GoogleSheetsClient._handle_error(e, "드롭다운 설정")

    @staticmethod
    async def set_conditional_format(
        credentials: Credentials,
        spreadsheet_id: str,
        range: str,
        rules: list,
    ) -> dict:
        """값 일치 기반 조건부 서식 규칙을 추가. rules=[{"value":..., "background":...}]"""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            grid = GoogleSheetsClient._resolve_grid_range(service, spreadsheet_id, range)
            requests = []
            for rule in rules:
                requests.append({
                    "addConditionalFormatRule": {
                        "rule": {
                            "ranges": [grid],
                            "booleanRule": {
                                "condition": {
                                    "type": "TEXT_EQ",
                                    "values": [{"userEnteredValue": str(rule["value"])}],
                                },
                                "format": {
                                    "backgroundColor": GoogleSheetsClient._hex_to_rgb(rule["background"]),
                                },
                            },
                        },
                        "index": 0,
                    }
                })
            return service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ).execute()

        try:
            await asyncio.to_thread(_call)
            return {"status": "ok", "range": range, "rule_count": len(rules)}
        except (HttpError, ValueError, KeyError) as e:
            if isinstance(e, KeyError):
                return {"error": f"각 규칙에는 'value'와 'background' 키가 필요합니다 (누락: {e}).", "_status": "error"}
            if isinstance(e, DriveAccessDenied):
                return {"error": str(e), "_status": "denied"}
            if isinstance(e, ValueError):
                return {"error": str(e), "_status": "error"}
            return GoogleSheetsClient._handle_error(e, "조건부 서식 설정")

    @staticmethod
    async def set_column_widths(
        credentials: Credentials,
        spreadsheet_id: str,
        sheet: str,
        widths: list,
    ) -> dict:
        """sheet의 A열부터 순서대로 열 너비(픽셀)를 설정. widths=[120, 80, ...]"""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            sheet_id = GoogleSheetsClient._resolve_sheet_id(service, spreadsheet_id, sheet)
            requests = []
            for i, w in enumerate(widths):
                requests.append({
                    "updateDimensionProperties": {
                        "range": {
                            "sheetId": sheet_id,
                            "dimension": "COLUMNS",
                            "startIndex": i,
                            "endIndex": i + 1,
                        },
                        "properties": {"pixelSize": int(w)},
                        "fields": "pixelSize",
                    }
                })
            return service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ).execute()

        try:
            await asyncio.to_thread(_call)
            return {"status": "ok", "sheet": sheet, "widths": widths}
        except (HttpError, ValueError) as e:
            if isinstance(e, DriveAccessDenied):
                return {"error": str(e), "_status": "denied"}
            if isinstance(e, ValueError):
                return {"error": str(e), "_status": "error"}
            return GoogleSheetsClient._handle_error(e, "열 너비 설정")

    @staticmethod
    async def set_wrap(credentials: Credentials, spreadsheet_id: str, range: str) -> dict:
        """범위 셀에 텍스트 줄바꿈(WRAP)을 적용."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            grid = GoogleSheetsClient._resolve_grid_range(service, spreadsheet_id, range)
            requests = [
                {
                    "repeatCell": {
                        "range": grid,
                        "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
                        "fields": "userEnteredFormat.wrapStrategy",
                    }
                }
            ]
            return service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ).execute()

        try:
            await asyncio.to_thread(_call)
            return {"status": "ok", "range": range}
        except (HttpError, ValueError) as e:
            if isinstance(e, DriveAccessDenied):
                return {"error": str(e), "_status": "denied"}
            if isinstance(e, ValueError):
                return {"error": str(e), "_status": "error"}
            return GoogleSheetsClient._handle_error(e, "줄바꿈 설정")

    @staticmethod
    async def create_filter(credentials: Credentials, spreadsheet_id: str, range: str) -> dict:
        """범위에 기본 필터를 생성."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            grid = GoogleSheetsClient._resolve_grid_range(service, spreadsheet_id, range)
            requests = [{"setBasicFilter": {"filter": {"range": grid}}}]
            return service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ).execute()

        try:
            await asyncio.to_thread(_call)
            return {"status": "ok", "range": range}
        except (HttpError, ValueError) as e:
            if isinstance(e, DriveAccessDenied):
                return {"error": str(e), "_status": "denied"}
            if isinstance(e, ValueError):
                return {"error": str(e), "_status": "error"}
            return GoogleSheetsClient._handle_error(e, "필터 생성")

    @staticmethod
    async def delete_sheet(credentials: Credentials, spreadsheet_id: str, sheet_id: int) -> dict:
        """sheetId로 sheet를 삭제."""

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            requests = [{"deleteSheet": {"sheetId": sheet_id}}]
            return service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ).execute()

        try:
            await asyncio.to_thread(_call)
            return {"status": "ok", "deleted_sheet_id": sheet_id}
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "sheet 삭제")

    @staticmethod
    async def batch_update(credentials: Credentials, spreadsheet_id: str, requests: list) -> dict:
        """원시 Sheets batchUpdate 요청을 그대로 전달하는 escape hatch.

        고급 케이스에서 위 전용 도구로 표현되지 않는 작업을 직접 수행할 때 사용.
        """

        def _call():
            GoogleSheetsClient._assert_allowed_sync(credentials, spreadsheet_id)
            service = build("sheets", "v4", credentials=credentials)
            return service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id, body={"requests": requests}
            ).execute()

        try:
            result = await asyncio.to_thread(_call)
            return {
                "status": "ok",
                "request_count": len(requests),
                "replies": result.get("replies", []),
            }
        except DriveAccessDenied as e:
            return {"error": str(e), "_status": "denied"}
        except HttpError as e:
            return GoogleSheetsClient._handle_error(e, "batchUpdate 실행")
