"""MCP 레이어 접근 제어.

두 개의 보호 계층으로 동작한다:

1. **프로젝트 allowlist (MCP 강제)** — `ALLOWED_PROJECT_IDS`에 등록된 프로젝트만 접근 가능.
   비어 있으면 모든 접근을 차단(fail-closed)한다. execute_sql은 dry-run으로 추출한
   referenced_tables를 검증하여 cross-project 참조까지 차단한다. 단, authorized view가
   내부적으로 참조하는 소스 테이블(사용자가 쿼리 텍스트에 직접 쓰지 않은 테이블)은 이
   검증에서 제외한다 — 그 접근 가능 여부는 이미 BigQuery IAM(authorized view 권한)이
   강제하고 있으므로, MCP가 중복으로 막으면 정상적인 authorized view 사용을 깨뜨린다.
2. **데이터셋 단위 차등 권한 (BigQuery IAM 강제)** — 모든 API 호출은 호출한 사용자 본인
   권한의 credentials로 수행되므로(AUTH_MODE=oauth면 사용자 OAuth 직접, AUTH_MODE=dwd면
   서비스 계정이 해당 사용자를 위임(DWD)해서 파생한 credentials), 사용자가 IAM 권한을
   가진 데이터셋만 실제로 읽을 수 있다. `ALLOWED_DATASET_IDS`로 MCP 레벨에서 추가
   화이트리스트를 둘 수도 있다. `DISALLOWED_DATASET_IDS`는 이 화이트리스트보다 항상
   우선하는 차단 목록 — 프로젝트가 허용됐어도 여기 등록된 데이터셋은 무조건 막는다
   (다른 서비스 전용 데이터셋을 같은 프로젝트 안에서 예외적으로 숨길 때 사용).
"""

import logging

import sqlglot
from sqlglot import expressions as sqlglot_exp

from config import settings

logger = logging.getLogger(__name__)


class AccessDeniedError(Exception):
    """허용되지 않은 프로젝트/데이터셋/쿼리 접근 시 발생."""


def _dataset_keys(project_id: str, dataset_id: str) -> set[str]:
    return {f"{project_id}.{dataset_id}", dataset_id}


def is_project_allowed(project_id: str) -> bool:
    allow = settings.allowed_projects()
    return bool(allow) and project_id in allow


def is_dataset_disallowed(project_id: str, dataset_id: str) -> bool:
    deny = settings.disallowed_datasets()
    return bool(deny) and bool(_dataset_keys(project_id, dataset_id) & set(deny))


def is_dataset_allowed(project_id: str, dataset_id: str) -> bool:
    if not is_project_allowed(project_id):
        return False
    if is_dataset_disallowed(project_id, dataset_id):
        return False
    allow = settings.allowed_datasets()
    if not allow:
        # 데이터셋 단위 제한 미설정 → 프로젝트 + BigQuery IAM에 위임
        return True
    return bool(_dataset_keys(project_id, dataset_id) & set(allow))


def ensure_project_allowed(project_id: str) -> None:
    if not project_id:
        raise AccessDeniedError("project_id가 비어 있습니다. 접근할 GCP 프로젝트를 지정해 주세요.")
    if not settings.allowed_projects():
        raise AccessDeniedError(
            "허용된 프로젝트가 설정되지 않았습니다. 관리자에게 ALLOWED_PROJECT_IDS 설정을 요청해 주세요."
        )
    if not is_project_allowed(project_id):
        raise AccessDeniedError(
            f"프로젝트 '{project_id}'는 허용 목록에 없습니다. "
            f"허용 프로젝트: {', '.join(settings.allowed_projects())}"
        )


def ensure_dataset_allowed(project_id: str, dataset_id: str) -> None:
    ensure_project_allowed(project_id)
    if is_dataset_disallowed(project_id, dataset_id):
        raise AccessDeniedError(
            f"데이터셋 '{project_id}.{dataset_id}'는 차단 목록(DISALLOWED_DATASET_IDS)에 있습니다."
        )
    if not is_dataset_allowed(project_id, dataset_id):
        raise AccessDeniedError(
            f"데이터셋 '{project_id}.{dataset_id}'는 허용 목록에 없습니다."
        )


def extract_direct_dataset_refs(query: str, default_project: str) -> set[tuple[str, str]] | None:
    """쿼리 텍스트에 사용자가 직접 쓴 (project, dataset) 조합만 추출.

    authorized view의 소스 테이블처럼 쿼리 텍스트에는 없고 dry-run 확장으로만
    나타나는 참조는 여기 포함되지 않는다 — ensure_tables_allowed가 이를 이용해
    "직접 참조"와 "뷰 확장으로 노출된 참조"를 구분한다.

    파싱 실패 시 None을 반환 — 호출측은 이를 "구분 불가"로 보고 fail-closed로
    모든 referenced_tables를 엄격 검증해야 한다.
    """
    try:
        parsed = sqlglot.parse_one(query, read="bigquery")
    except Exception:
        logger.warning("SQL 파싱 실패 - 직접 참조 테이블 추출 불가, 전체 참조 테이블에 allowlist 적용")
        return None

    refs: set[tuple[str, str]] = set()
    for table in parsed.find_all(sqlglot_exp.Table):
        if not table.db:
            continue  # 데이터셋 한정자 없음 (CTE 이름 등) - 실제 테이블 참조가 아님
        project = table.catalog or default_project
        refs.add((project, table.db))
    return refs


def ensure_tables_allowed(tables, direct_refs: set[tuple[str, str]] | None) -> None:
    """dry-run referenced_tables(google.cloud.bigquery.TableReference 리스트) 검증.

    direct_refs가 None이면(파싱 실패) 모든 테이블을 엄격 검증한다(fail-closed).
    direct_refs가 주어지면, 그 안에 없는 (project, dataset)는 authorized view가
    내부적으로 확장한 소스 테이블로 간주하고 allowlist 검증을 건너뛴다 — 접근
    가능 여부는 BigQuery IAM(authorized view 권한)에 위임한다.
    """
    for t in tables:
        if direct_refs is not None and (t.project, t.dataset_id) not in direct_refs:
            logger.info(
                "참조 테이블 '%s.%s'는 쿼리에 직접 명시되지 않음(authorized view 확장으로 추정) "
                "- allowlist 검증 생략, BigQuery IAM에 위임",
                t.project,
                t.dataset_id,
            )
            continue
        ensure_dataset_allowed(t.project, t.dataset_id)
