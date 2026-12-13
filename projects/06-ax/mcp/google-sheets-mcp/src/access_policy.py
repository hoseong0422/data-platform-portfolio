"""Drive 문서 접근 판정 — 공유 드라이브 허용 목록 + 사용자별 예외.

정책 (설계: docs/user-exception-policy-design.md)
- 공유 드라이브 문서: 허용/차단 목록(drive_policy)만 따른다. 예외 대상자도 동일.
- 공유 드라이브 밖 문서(내 드라이브 등): 일반 구성원은 거부. 예외 대상자는 **읽기 도구에 한해** 허용하며,
  범위는 사용자 항목의 scope 로 정한다.
  - scope="named_share"(기본): 본인 소유이거나 본인 계정이 이름으로 지정된 공유(직접 공유·폴더 상속)만.
    도메인 링크 공유·그룹 공유만 된 문서는 거부. 허용 목록 밖 공유 드라이브 문서도 거부.
  - scope="drive_access": 본인이 Drive 에서 열 수 있는 문서 전부(공유 드라이브 허용 목록 무시, 그룹·링크 공유 포함).
    차단 목록(BLOCKED_DRIVE_IDS)은 그대로 적용.
  - 외부 도메인 소유 문서는 allow_external_owner=true 일 때만 허용(기본 거부).

판정 방법
- 뷰어·댓글 작성자는 권한 목록(`permissionIds`·`permissions.*`)을 조회할 수 없다(실측: 필드 누락/403).
- 대신 Drive 검색 조건 `'<email>' in owners/writers/readers` 를 쓴다. 이 조건은 이름으로 지정된
  공유에만 매칭되고 도메인·그룹 공유에는 매칭되지 않는다(2026-11-04 실측). Google 문서에 명시된
  동작이 아니므로 test/probe_named_share.py 로 정기 점검한다.

예외 설정 파일(DRIVE_EXCEPTION_POLICY_FILE, JSON)
    {"owner_domains": ["example.com"],
     "users": [{"email": "...", "expires_at": "YYYY-MM-DD", "approval_ref": "...",
                "scope": "named_share|drive_access", "allow_external_owner": false}]}
- 파일이 없거나 파싱에 실패하면 예외를 적용하지 않는다(fail-closed).
- 필수 값이 빠진 사용자 항목만 무시한다. 만료일은 KST 기준 그날 끝까지 유효하다.
"""

import json
import logging
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from config import settings
from drive_policy import get_drive_policy

logger = logging.getLogger(__name__)

# KST 고정 offset — slim 이미지에 tzdata 가 없어 zoneinfo 를 쓰지 않는다(server.py 와 동일).
KST = timezone(timedelta(hours=9), "KST")

SPREADSHEET_MIME = "application/vnd.google-apps.spreadsheet"
DOCUMENT_MIME = "application/vnd.google-apps.document"
PRESENTATION_MIME = "application/vnd.google-apps.presentation"

# 거부 메시지에 쓰는 문서 종류 이름
MIME_LABEL = {
    SPREADSHEET_MIME: "spreadsheets 문서",
    DOCUMENT_MIME: "Google Docs 문서",
    PRESENTATION_MIME: "Google Slides 프레젠테이션",
}

# 이름 지정 공유 판정·목록 조회 시 페이지 상한. 넘으면 거부(판정) / 거기까지만 반환(목록).
MAX_PAGES = 10
# 만료 며칠 전부터 경고 로그를 남길지
EXPIRY_WARNING_DAYS = 30

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SCOPE_NAMED_SHARE = "named_share"
SCOPE_DRIVE_ACCESS = "drive_access"
_SCOPES = (SCOPE_NAMED_SHARE, SCOPE_DRIVE_ACCESS)

DENY_MESSAGES = {
    "blocked": (
        "허용된 공유 드라이브에 속한 {label}만 접근할 수 있습니다. "
        "이 문서는 접근이 허용된 공유 드라이브에 있지 않습니다."
    ),
    "not_in_allowlist": (
        "허용된 공유 드라이브에 속한 {label}만 접근할 수 있습니다. "
        "이 문서는 접근이 허용된 공유 드라이브에 있지 않습니다."
    ),
    "exception_write_not_allowed": (
        "공유 드라이브 밖 문서는 읽기만 허용됩니다. 이 문서는 수정할 수 없습니다."
    ),
    "exception_unsupported_type": (
        "{label}만 접근할 수 있습니다. 바로가기라면 원본 문서의 ID 를 사용해 주세요."
    ),
    "exception_external_owner": "외부 도메인이 소유한 문서는 접근할 수 없습니다.",
    "exception_not_named_share": (
        "본인 계정이 직접(또는 폴더 공유로) 지정된 문서만 접근할 수 있습니다. "
        "도메인 링크 공유·그룹 공유로만 열리는 문서는 접근할 수 없습니다."
    ),
}


class DriveAccessDenied(ValueError):
    """접근 정책 위반. ValueError 하위라 기존 오류 처리 경로에서 사용자 메시지로 반환된다."""

    def __init__(self, message: str, reason_code: str = "denied"):
        super().__init__(message)
        self.reason_code = reason_code


# ---------------------------------------------------------------------------
# 판정 결과 캡처 — 감사 로그(tool_result)에 정책 경로를 남기기 위한 요청 단위 저장소
# ---------------------------------------------------------------------------

# server._audit 이 도구 호출마다 새 dict 를 심고, 판정 함수가 채우고, server._audit_result 가 읽는다.
# asyncio.to_thread 는 컨텍스트를 복사하지만 dict 는 같은 객체를 가리키므로 스레드에서 쓴 값이 보인다.
_decision: ContextVar[Optional[dict]] = ContextVar("drive_policy_decision", default=None)


def begin_capture() -> None:
    _decision.set({})


def record(**fields) -> None:
    holder = _decision.get()
    if holder is not None:
        holder.update({k: v for k, v in fields.items() if v is not None})


def captured() -> dict:
    return dict(_decision.get() or {})


# ---------------------------------------------------------------------------
# 예외 설정 로드
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExceptionGrant:
    email: str
    expires_at: date
    approval_ref: str
    scope: str = SCOPE_NAMED_SHARE
    allow_external_owner: bool = False


@dataclass(frozen=True)
class ExceptionPolicy:
    owner_domains: frozenset
    grants: dict  # 소문자 email -> ExceptionGrant


EMPTY_POLICY = ExceptionPolicy(frozenset(), {})

_cache = {"ts": 0.0, "raw": None, "policy": EMPTY_POLICY}
# 만료 경고/만료 로그를 사용자별로 파드당 하루 한 번만 남기기 위한 기록: (email, kind) -> date
_warned: dict = {}


def _today_kst() -> date:
    return datetime.now(KST).date()


def _log(level: int, payload: dict) -> None:
    logger.log(level, json.dumps(payload, ensure_ascii=False))


def parse_policy(raw: str) -> ExceptionPolicy:
    """설정 JSON 을 해석한다. 전체가 잘못되면 EMPTY_POLICY, 잘못된 사용자 항목은 그 항목만 버린다."""
    try:
        data = json.loads(raw)
    except ValueError as e:
        _log(logging.ERROR, {"event": "drive_exception_config_invalid", "reason": f"json_parse_error: {e}"})
        return EMPTY_POLICY
    if not isinstance(data, dict):
        _log(logging.ERROR, {"event": "drive_exception_config_invalid", "reason": "root_not_object"})
        return EMPTY_POLICY

    domains = data.get("owner_domains")
    if not isinstance(domains, list) or not all(isinstance(d, str) and d.strip() for d in domains) or not domains:
        _log(logging.ERROR, {"event": "drive_exception_config_invalid", "reason": "owner_domains_missing"})
        return EMPTY_POLICY
    owner_domains = frozenset(d.strip().lower() for d in domains)

    users = data.get("users")
    if not isinstance(users, list):
        _log(logging.ERROR, {"event": "drive_exception_config_invalid", "reason": "users_not_list"})
        return EMPTY_POLICY

    grants = {}
    for idx, u in enumerate(users):
        problems = []
        if not isinstance(u, dict):
            problems.append("entry_not_object")
            u = {}
        email = u.get("email")
        expires = u.get("expires_at")
        approval = u.get("approval_ref")
        if not (isinstance(email, str) and "@" in email):
            problems.append("email")
        if not (isinstance(expires, str) and _DATE_RE.match(expires)):
            problems.append("expires_at")
        if not (isinstance(approval, str) and approval.strip()):
            problems.append("approval_ref")
        scope = u.get("scope", SCOPE_NAMED_SHARE)
        if scope not in _SCOPES:
            problems.append("scope")
        allow_external = u.get("allow_external_owner", False)
        if not isinstance(allow_external, bool):
            problems.append("allow_external_owner")
        expires_date = None
        if "expires_at" not in problems:
            try:
                expires_date = date.fromisoformat(expires)
            except ValueError:
                problems.append("expires_at")
        if problems:
            _log(logging.ERROR, {
                "event": "drive_exception_config_invalid",
                "reason": "user_entry_invalid",
                "index": idx,
                "fields": problems,
            })
            continue
        key = email.strip().lower()
        grants[key] = ExceptionGrant(
            email=key, expires_at=expires_date, approval_ref=approval.strip(),
            scope=scope, allow_external_owner=allow_external,
        )
    return ExceptionPolicy(owner_domains=owner_domains, grants=grants)


def get_exception_policy() -> ExceptionPolicy:
    """설정 파일을 TTL 캐시로 읽는다(drive_policy 와 같은 주기). 파일이 없으면 예외 없음."""
    now = time.monotonic()
    if _cache["ts"] and (now - _cache["ts"]) < settings.drive_policy_cache_ttl:
        return _cache["policy"]

    path = settings.drive_exception_policy_file
    raw = ""
    if path:
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except OSError:
            raw = ""

    if raw != _cache["raw"]:
        policy = parse_policy(raw) if raw.strip() else EMPTY_POLICY
        _log(logging.INFO, {
            "event": "drive_exception_policy_loaded",
            "configured": bool(path),
            "user_count": len(policy.grants),
        })
        _cache.update(raw=raw, policy=policy)
    _cache["ts"] = now
    return _cache["policy"]


def _warn_once(email: str, kind: str, payload: dict, level: int) -> None:
    today = _today_kst()
    if _warned.get((email, kind)) == today:
        return
    _warned[(email, kind)] = today
    _log(level, payload)


def get_active_grant(email: Optional[str]) -> Optional[ExceptionGrant]:
    """유효한(만료 전) 예외가 있으면 반환. 만료 임박·만료 시 하루 한 번 로그를 남긴다."""
    if not email:
        return None
    grant = get_exception_policy().grants.get(email.strip().lower())
    if grant is None:
        return None
    today = _today_kst()
    days_left = (grant.expires_at - today).days
    if days_left < 0:
        _warn_once(grant.email, "expired", {
            "event": "drive_exception_expired",
            "email": grant.email,
            "expires_at": grant.expires_at.isoformat(),
            "approval_ref": grant.approval_ref,
        }, logging.WARNING)
        return None
    if days_left <= EXPIRY_WARNING_DAYS:
        _warn_once(grant.email, "expiring", {
            "event": "drive_exception_expiring",
            "email": grant.email,
            "expires_at": grant.expires_at.isoformat(),
            "days_left": days_left,
            "approval_ref": grant.approval_ref,
        }, logging.WARNING)
    return grant


# ---------------------------------------------------------------------------
# 판정
# ---------------------------------------------------------------------------


def _q_escape(value: str) -> str:
    """Drive 검색 쿼리 문자열 리터럴 이스케이프(백슬래시 먼저)."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def named_share_clause(email: str) -> str:
    e = _q_escape(email)
    return f"('{e}' in owners or '{e}' in writers or '{e}' in readers)"


def _owner_domain_ok(owners: list, owner_domains: frozenset) -> bool:
    emails = [o.get("emailAddress", "") for o in owners or [] if isinstance(o, dict)]
    if not emails or not all("@" in e for e in emails):
        return False
    return all(e.rsplit("@", 1)[1].lower() in owner_domains for e in emails)


def _deny(code: str, file_id: str, drive_id: Optional[str], policy_path: str, mime: str = SPREADSHEET_MIME) -> None:
    record(policy_path=policy_path, reason_code=code, drive_id=drive_id)
    _log(logging.WARNING, {
        "event": "drive_access_denied",
        "file_id": file_id,
        "drive_id": drive_id,
        "reason": code,
        "policy_path": policy_path,
    })
    label = MIME_LABEL.get(mime, "문서")
    raise DriveAccessDenied(DENY_MESSAGES[code].format(label=label), code)


def named_share_match(drive, email: str, file_id: str, name: str, mime: str) -> bool:
    """검색 조건으로 해당 파일이 사용자에게 이름 지정 공유(또는 소유)되어 있는지 확인한다."""
    q = (
        f"name = '{_q_escape(name)}' and mimeType = '{mime}' and trashed = false "
        f"and {named_share_clause(email)}"
    )
    token = None
    for _ in range(MAX_PAGES):
        kwargs = {"q": q, "corpora": "user", "fields": "nextPageToken,files(id)", "pageSize": 100}
        if token:
            kwargs["pageToken"] = token
        res = drive.files().list(**kwargs).execute()
        if any(f.get("id") == file_id for f in res.get("files", [])):
            return True
        token = res.get("nextPageToken")
        if not token:
            return False
    _log(logging.WARNING, {"event": "named_share_page_limit", "file_id": file_id})
    return False


def authorize_file(
    drive,
    file_id: str,
    *,
    action: str,
    email: Optional[str],
    get_drive_id: Callable,
    expected_mime: str = SPREADSHEET_MIME,
) -> None:
    """파일 단위 접근 판정. 거부 시 DriveAccessDenied, 허용 시 반환값 없음.

    action: "read" 일 때만 예외 경로가 적용된다. 그 외(update/delete 등)는 허용 목록 규칙만 따른다.
    get_drive_id: (drive, file_id) -> driveId|None. 공유 드라이브 소속 캐시(sheets_client)를 재사용한다.
    """
    allowed, blocked = get_drive_policy()
    if not allowed and not blocked:
        record(policy_path="unrestricted")
        return

    drive_id = get_drive_id(drive, file_id)
    if drive_id:
        if blocked and drive_id in blocked:
            _deny("blocked", file_id, drive_id, "shared_drive_allowlist", expected_mime)
        if allowed and drive_id not in allowed:
            # scope=drive_access 예외 대상자의 읽기는 허용 목록 밖 공유 드라이브도 허용한다.
            # get_drive_id 가 사용자 자격으로 files.get 에 성공했다는 것 자체가 Drive 접근 권한의 증거다.
            grant = get_active_grant(email) if action == "read" else None
            if grant is not None and grant.scope == SCOPE_DRIVE_ACCESS:
                record(policy_path="user_exception", exception_basis="drive_access",
                       approval_ref=grant.approval_ref, drive_id=drive_id)
                return
            _deny("not_in_allowlist", file_id, drive_id, "shared_drive_allowlist", expected_mime)
        record(policy_path="shared_drive_allowlist", drive_id=drive_id)
        return

    # 공유 드라이브 밖 문서
    if not allowed:
        # 차단 목록만 설정된 경우의 기존 동작(내 드라이브 문서 허용)을 유지한다.
        record(policy_path="blocklist_only")
        return

    grant = get_active_grant(email)
    if grant is None:
        _deny("not_in_allowlist", file_id, None, "shared_drive_allowlist", expected_mime)
    if action != "read":
        _deny("exception_write_not_allowed", file_id, None, "user_exception", expected_mime)

    meta = drive.files().get(
        fileId=file_id,
        fields="id,name,mimeType,ownedByMe,owners(emailAddress)",
        supportsAllDrives=True,
    ).execute()
    if meta.get("mimeType") != expected_mime:
        _deny("exception_unsupported_type", file_id, None, "user_exception", expected_mime)
    if not grant.allow_external_owner and not _owner_domain_ok(meta.get("owners"), get_exception_policy().owner_domains):
        _deny("exception_external_owner", file_id, None, "user_exception", expected_mime)

    if meta.get("ownedByMe"):
        basis = "owner"
    elif grant.scope == SCOPE_DRIVE_ACCESS:
        basis = "drive_access"  # 사용자 자격으로 메타데이터 조회에 성공 = Drive 에서 열 수 있음
    elif named_share_match(drive, email, file_id, meta.get("name", ""), expected_mime):
        basis = "named_share"
    else:
        _deny("exception_not_named_share", file_id, None, "user_exception", expected_mime)

    record(policy_path="user_exception", exception_basis=basis, approval_ref=grant.approval_ref)


def list_named_share_files(
    drive, email: str, *, base_q: str, fields_inner: str, limit: int, order_by: Optional[str] = "modifiedTime desc",
) -> list:
    """예외 대상자용 목록/검색 추가 조회.

    - scope=named_share: 공유 드라이브 밖에서 본인 소유·이름 지정 공유 문서만(corpora=user + 검색 조건).
    - scope=drive_access: 본인이 볼 수 있는 모든 드라이브의 문서(corpora=allDrives). 차단 드라이브는 제외.
    외부 도메인 소유 문서는 allow_external_owner 가 아니면 제외한다(공유 드라이브 문서는 소유자가 없어 해당 없음).
    base_q 에는 mimeType·trashed·이름 조건을 넣는다. fields_inner 에는 driveId·owners 가 포함돼야 한다.
    """
    grant = get_active_grant(email)
    if grant is None:
        return []
    drive_access = grant.scope == SCOPE_DRIVE_ACCESS
    owner_domains = get_exception_policy().owner_domains
    _, blocked = get_drive_policy()
    q = base_q if drive_access else f"{base_q} and {named_share_clause(email)}"
    out, token = [], None
    for _ in range(MAX_PAGES):
        kwargs = {"q": q, "fields": f"nextPageToken,files({fields_inner})", "pageSize": 100}
        if drive_access:
            kwargs.update(corpora="allDrives", includeItemsFromAllDrives=True, supportsAllDrives=True)
        else:
            kwargs["corpora"] = "user"
        if order_by:  # 본문(fullText) 검색은 정렬 없이 관련도 순을 쓴다
            kwargs["orderBy"] = order_by
        if token:
            kwargs["pageToken"] = token
        res = drive.files().list(**kwargs).execute()
        for f in res.get("files", []):
            did = f.get("driveId")
            if did:
                if not drive_access or (blocked and did in blocked):
                    continue  # named_share 는 공유 드라이브를 허용 목록 경로에서만 다룬다 / 차단 드라이브 제외
            elif not grant.allow_external_owner and not _owner_domain_ok(f.get("owners"), owner_domains):
                continue
            out.append(f)
            if len(out) >= limit:
                return out
        token = res.get("nextPageToken")
        if not token:
            break
    return out
