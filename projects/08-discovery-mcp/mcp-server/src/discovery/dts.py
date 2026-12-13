"""discovery.dts — BigQuery Data Transfer Service(예약쿼리) 메타 조회.

audit 로그(catalog_audit_jobs)에는 예약쿼리의 사람용 이름·config_id·스케줄이 없다.
그 정보는 DTS(Data Transfer Service)에만 있으므로 여기서 list_transfer_configs 로
가져와, destination 테이블(정규화) 기준 맵을 만들어 scheduled.py 가 보강하게 한다.

  - 이름(display_name), 콘솔 URL(config_id 기반), 실제 스케줄(cron 문구), disabled 여부

예약쿼리는 prod-project(데이터 BQ, 프로젝트 번호 510431973101)/us 에 있다 — 카탈로그
프로젝트(analytics-project)가 아니다. 권한/네트워크 문제로 실패하면 빈 맵을 돌려주어 scheduled.py
가 합성 이름으로 폴백하게 한다(핵심 분석은 audit 만으로 동작).

NOTE(아키텍처): 이 라이브 DTS 호출은 local 테스트 편의용 브리지다. 운영(HTTP/멀티유저)
경로는 airflow-dags DAG 이 catalog_scheduled_queries 로 materialize 하고 MCP 가 join 하는
것 — 그때 이 모듈은 "테이블 없을 때 폴백"으로 격하한다.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

loglog = logging.getLogger("discovery.dts")

try:
    from context import current_google_creds
except ImportError:  # 단독 import 방어
    current_google_creds = None

# 예약쿼리가 사는 곳 (데이터 BQ). 카탈로그(analytics-project)와 다름.
SQ_PROJECT = "prod-project"
SQ_LOCATION = "us"
_SQ_DATA_SOURCE = "scheduled_query"

# 템플릿 date 토큰(`_{run_time-24h|"%Y%m%d"}` 등) → `_*`. audit 의 `_YYYYMMDD→_*` 와 동일 키.
_TEMPLATE_TOKEN_RE = re.compile(r"_?\{[^}]*\}")

# date 샤드 suffix(`_YYYYMMDD`/`_YYYYMM`) → `_*`. scheduled.py 의 _NORM_RE 와 동일.
_SHARD_RE = re.compile(r"_[0-9]{6,8}$")

# DML형 예약쿼리(template 없음)의 대상 테이블 추출: INSERT INTO / MERGE [INTO] /
# CREATE [OR REPLACE] TABLE 뒤 backtick 테이블명.
_DML_TARGET_RE = re.compile(
    r"(?:INSERT\s+INTO|MERGE(?:\s+INTO)?|CREATE\s+(?:OR\s+REPLACE\s+)?TABLE(?:\s+IF\s+NOT\s+EXISTS)?)"
    r"\s+`([^`]+)`",
    re.IGNORECASE,
)

# 프로세스 단위 캐시 (key: (project, location)). 예약쿼리 config 는 거의 안 바뀌므로
# 매 도구 호출마다 재조회하지 않는다. local ADC 단일 사용자 기준.
_CACHE: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}


def _norm_template(dataset: str, template: str) -> str:
    """`{project}.{dataset}.{정규화 테이블}` 키 — scheduled.py 의 destination 정규화와 일치."""
    table = _TEMPLATE_TOKEN_RE.sub("_*", template or "")
    table = _SHARD_RE.sub("_*", table)
    return f"{SQ_PROJECT}.{dataset}.{table}"


def _dml_target_keys(query: str, dataset: str) -> list[str]:
    """DML형 SQ(template 없음)의 대상 테이블을 쿼리에서 모두 추출해 정규화 키로.

    한 예약쿼리 스크립트가 temp 테이블 + 최종 테이블 여러 개에 쓸 수 있으므로
    매치를 전부 등록한다(첫 매치가 중간 temp 라 빗나가는 것 방지). 1~3 파트 허용:
    3파트는 그대로, 2파트는 SQ_PROJECT 접두, 1파트는 config destination dataset 보강.
    """
    keys: list[str] = []
    for m in _DML_TARGET_RE.finditer(query or ""):
        parts = m.group(1).split(".")
        if len(parts) == 3:
            proj, ds, tbl = parts
        elif len(parts) == 2:
            proj, ds, tbl = SQ_PROJECT, parts[0], parts[1]
        elif len(parts) == 1 and dataset:
            proj, ds, tbl = SQ_PROJECT, dataset, parts[0]
        else:
            continue
        keys.append(f"{proj}.{ds}.{_SHARD_RE.sub('_*', tbl)}")
    return keys


def _console_url(config_id: str) -> str:
    return (
        "https://console.cloud.google.com/bigquery/scheduled-queries/"
        f"locations/{SQ_LOCATION}/configs/{config_id}/runs?project={SQ_PROJECT}"
    )


def scheduled_query_map(
    project: str = SQ_PROJECT,
    location: str = SQ_LOCATION,
    use_cache: bool = True,
) -> dict[str, dict[str, Any]]:
    """정규화 destination(`project.dataset.table[_*]`) → 예약쿼리 메타 맵.

    값: {config_id, display_name, url, schedule, disabled, dataset, table_template}.
    실패 시 {} (scheduled.py 가 합성 이름으로 폴백).
    """
    cache_key = (project, location)
    if use_cache and cache_key in _CACHE:
        return _CACHE[cache_key]

    out: dict[str, dict[str, Any]] = {}
    try:
        from google.cloud import bigquery_datatransfer

        creds = current_google_creds.get() if current_google_creds is not None else None
        client = bigquery_datatransfer.DataTransferServiceClient(credentials=creds)
        parent = f"projects/{project}/locations/{location}"
        for cfg in client.list_transfer_configs(parent=parent):
            if cfg.data_source_id != _SQ_DATA_SOURCE:
                continue
            config_id = cfg.name.rsplit("/", 1)[-1]
            params = dict(cfg.params) if cfg.params else {}
            template = params.get("destination_table_name_template", "")
            dataset = cfg.destination_dataset_id or ""
            if template and dataset:
                keys = [_norm_template(dataset, template)]
            else:
                # DML형(INSERT/MERGE/CREATE) — 대상이 쿼리 본문에 있다(여러 개일 수 있음).
                keys = _dml_target_keys(params.get("query", ""), dataset)
            if not keys:
                continue  # 키를 못 만들면 매핑 불가 — 스킵(합성 이름 폴백)
            meta = {
                "config_id": config_id,
                "display_name": cfg.display_name or "",
                "url": _console_url(config_id),
                "schedule": cfg.schedule or "",
                "disabled": bool(getattr(cfg, "disabled", False)),
                "dataset": dataset,
                "table_template": template,
            }
            for key in keys:
                # 같은 destination 에 여러 config 충돌 시 enabled 우선.
                if key not in out or (out[key]["disabled"] and not meta["disabled"]):
                    out[key] = meta
    except Exception as e:  # 권한/네트워크/라이브러리 — 폴백
        loglog.warning("DTS scheduled query 메타 조회 실패(합성 이름 폴백): %s", e)
        out = {}

    if use_cache:
        _CACHE[cache_key] = out
    return out


def clear_cache() -> None:
    _CACHE.clear()
