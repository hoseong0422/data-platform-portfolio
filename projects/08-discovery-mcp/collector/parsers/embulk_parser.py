"""
Embulk Config 파서 — Q-G + Q-J

- 입력: airflow-dags repo 의 dags/prd/{*.py, config/*.yml}
- 출력: list[dict]  (catalog_staging_embulk_configs 적재용)

DAG 파일명 정규식, K8s Secret 추출, db_alias 매핑, GCS 패턴 skip 모두 처리.
GCS→BQ DAG (A101, D101 등)은 v1 스코프 아웃이므로 skip.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterable

import yaml


def _stringify(value):
    """Embulk yml의 임의 타입(dict/list/scalar)을 BQ STRING 컬럼용으로 정규화."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)

logger = logging.getLogger(__name__)

# 서비스코드 1글자 + 번호(0XX/1XX) + (선택)분기(-N) + _이름_주기[_suffix].py
# 주기 뒤에 임의 suffix 허용 (예: _daily_svcf, _daily_after_10_am, _hourly_gcs_bq, _daily_legacy)
DAG_NAME_RE = re.compile(
    r"^([A-Z])(\d+)(?:-\d+)?_(.+?)_(daily|hourly|monthly|multi[\w]*)(?:_.+)?\.py$"
)

# 실제 airflow-dags repo의 두 가지 secret 사용 패턴 모두 지원:
#   1) EmbulkDagFactory(..., db_secret_name='service-adb-credentials', ...)
#   2) Secret(secret='airflow/service-adb-credentials', ...) (K8s Secret 객체)
# 추출 결과는 'airflow/' prefix를 제거한 정규화된 이름.
SECRET_PATTERNS = [
    re.compile(
        r"""db_secret_name\s*=\s*['"]([A-Za-z0-9_./-]+-credentials)['"]""",
        re.MULTILINE,
    ),
    re.compile(
        r"""Secret\s*\([^)]*?secret\s*=\s*['"]([A-Za-z0-9_./-]+-credentials)['"]""",
        re.MULTILINE,
    ),
]

# v1 스코프 아웃: GCS→BQ 패턴
GCS_FACTORY_RE = re.compile(r"\bGCSTOBQFactory\b|gcs_to_bq_factory")

# DAG .py에 dataset_info=[{'dataset': 'service-adb', 'prefix': ''}, ...] 형태로
# default target dataset이 명시됨. 첫 매치만 사용 (다중 dataset DAG는 v2 보강).
DATASET_INFO_RE = re.compile(
    r"""['"]dataset['"]\s*:\s*['"]([^'"]+)['"]""",
    re.MULTILINE,
)
PREFIX_INFO_RE = re.compile(
    r"""['"]prefix['"]\s*:\s*['"]([^'"]*)['"]""",
    re.MULTILINE,
)

# target_table 의 날짜 샤드 Jinja 템플릿을 잘라 `_*` 샤드 그룹으로 정규화하기 위한 패턴.
# 예) "vision_histories_v2_{{ data_interval_start | ds_nodash }}" → "vision_histories_v2_*"
#     "{{" 부터 끝까지를 "*" 로 치환 (앞의 "_" 는 보존되어 "<base>_*" 형태가 됨).
_JINJA_SUFFIX_RE = re.compile(r"\{\{.*$", re.DOTALL)


@dataclass
class DagMeta:
    service_code: str
    dag_seq: str
    service_name: str
    schedule_kind: str  # daily / hourly / monthly / multi*


@dataclass
class ParseStats:
    yaml_files_total: int = 0
    yaml_files_parsed: int = 0
    yaml_files_skipped_gcs: list[str] = field(default_factory=list)
    yaml_files_no_dag_py: list[str] = field(default_factory=list)
    yaml_files_unparseable_name: list[str] = field(default_factory=list)
    yaml_files_no_secret: list[str] = field(default_factory=list)
    yaml_files_multi_secret: list[str] = field(default_factory=list)
    yaml_files_unmapped_secret: list[tuple[str, str]] = field(default_factory=list)
    yaml_files_no_default_dataset: list[str] = field(default_factory=list)
    rows_emitted: int = 0


def parse_dag_name(filename: str) -> DagMeta | None:
    m = DAG_NAME_RE.match(filename)
    if not m:
        return None
    schedule = m.group(4)
    # multi_schedule, multischedule 등 변형 흡수
    schedule_kind = "multi" if schedule.startswith("multi") else schedule
    return DagMeta(
        service_code=m.group(1),
        dag_seq=m.group(2),
        service_name=m.group(3),
        schedule_kind=schedule_kind,
    )


def extract_secrets(dag_py_text: str) -> list[str]:
    """DAG .py에서 db_secret 이름 추출. 'airflow/' prefix는 정규화하여 제거."""
    found: set[str] = set()
    for pat in SECRET_PATTERNS:
        for m in pat.findall(dag_py_text):
            name = m.split("/", 1)[-1] if "/" in m else m
            found.add(name)
    return sorted(found)


def is_gcs_dag(dag_py_text: str) -> bool:
    return bool(GCS_FACTORY_RE.search(dag_py_text))


def extract_default_target(dag_py_text: str) -> tuple[str | None, str]:
    """DAG .py에서 default target dataset과 prefix 추출.

    EmbulkDagFactory.create_dag(... dataset_info=[{'dataset': '...', 'prefix': ''}, ...] ...)
    의 첫 항목을 default로 사용. 다중 dataset은 v2에서 task별 분기.

    Returns:
        (dataset_or_none, prefix)
    """
    m = DATASET_INFO_RE.search(dag_py_text)
    dataset = m.group(1) if m else None
    pm = PREFIX_INFO_RE.search(dag_py_text)
    prefix = pm.group(1) if pm else ""
    return dataset, prefix


def _yaml_hash(yaml_path: Path) -> str:
    return hashlib.sha256(yaml_path.read_bytes()).hexdigest()[:16]


def _parse_embulk_tasks(yaml_path: Path) -> list[dict]:
    try:
        with yaml_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception as e:
        logger.warning("YAML parse failed for %s: %s", yaml_path, e)
        return []
    if not isinstance(data, dict):
        return []
    tasks = data.get("embulk_tasks") or []
    return [t for t in tasks if isinstance(t, dict)]


def build_rows(
    repo_root: str | Path,
    db_alias_map: dict[str, str],
    *,
    target_project: str = "prod-project",
    snapshot_date: date | None = None,
) -> tuple[list[dict], ParseStats]:
    """airflow-dags repo를 훑어서 staging 적재용 row 리스트 생성.

    Args:
        repo_root: airflow-dags repo 의 루트 경로
        db_alias_map: secret name -> db_alias 매핑 (config/db_alias_map.yml의 'secrets' 섹션)
        target_project: BQ target project (yaml에 명시 안 되면 default)
        snapshot_date: 스냅샷 날짜 (None이면 호출 시점 today)

    Returns:
        (rows, stats)
    """
    repo = Path(repo_root)
    config_dir = repo / "dags" / "prd" / "config"
    py_dir = repo / "dags" / "prd"
    snapshot = snapshot_date or date.today()

    if not config_dir.exists():
        raise FileNotFoundError(f"config dir not found: {config_dir}")

    rows: list[dict] = []
    stats = ParseStats()

    yml_files = sorted(config_dir.glob("*.yml")) + sorted(config_dir.glob("*.yaml"))
    stats.yaml_files_total = len(yml_files)

    for yml in yml_files:
        dag_filename = yml.stem + ".py"
        py_path = py_dir / dag_filename

        if not py_path.exists():
            stats.yaml_files_no_dag_py.append(yml.name)
            continue

        meta = parse_dag_name(dag_filename)
        if not meta:
            stats.yaml_files_unparseable_name.append(dag_filename)
            continue

        try:
            py_text = py_path.read_text(encoding="utf-8")
        except Exception as e:
            logger.warning("Failed to read %s: %s", py_path, e)
            continue

        # v1 스코프 아웃
        if is_gcs_dag(py_text):
            stats.yaml_files_skipped_gcs.append(dag_filename)
            continue

        secrets = extract_secrets(py_text)
        if not secrets:
            stats.yaml_files_no_secret.append(dag_filename)
            secret_name = None
            db_alias = None
        else:
            if len(secrets) > 1:
                stats.yaml_files_multi_secret.append(dag_filename)
            secret_name = secrets[0]  # 다중 시 첫 매치 default (v1 가정)
            db_alias = db_alias_map.get(secret_name)
            if not db_alias:
                stats.yaml_files_unmapped_secret.append((dag_filename, secret_name))

        # DAG .py 에서 default target dataset 추출 (yml에 명시 없을 때 fallback)
        default_dataset, default_prefix = extract_default_target(py_text)
        if not default_dataset:
            stats.yaml_files_no_default_dataset.append(dag_filename)

        tasks = _parse_embulk_tasks(yml)
        if not tasks:
            continue

        h = _yaml_hash(yml)
        rel_path = str(yml.relative_to(repo))

        for task in tasks:
            source_table = task.get("source_table")
            if not source_table:
                continue
            # target_dataset/target_table은 yml 우선, 없으면 DAG default 사용
            target_dataset = task.get("target_dataset") or default_dataset
            target_table_raw = task.get("target_table") or source_table
            # target_table에 prefix 적용 (yml에 직접 명시된 경우엔 prefix 적용 X)
            if not task.get("target_table") and default_prefix:
                target_table = f"{default_prefix}{source_table}"
            else:
                target_table = target_table_raw

            # 정규화: 멀티라인 yaml 값은 잡공백 제거
            target_table = target_table.strip() if isinstance(target_table, str) else target_table
            # 날짜 샤드용 Jinja 템플릿 suffix(`_{{ ... | ds_nodash }}` 등)는 해소된
            # 샤드명이 아니라 템플릿 문자열 그대로라, 샤드 그룹(`<base>_*`)으로 정규화한다.
            # 이래야 catalog_embulk_configs.target_table / embulk_lineage dst_asset_id /
            # embulk_assets bq_targets 가 실제 bq_sharded_group 자산(`project.dataset.<base>_*`)과
            # 매칭된다. (미정규화 시 ingestion_info·lineage 모두 0건)
            if isinstance(target_table, str) and "{{" in target_table:
                target_table = _JINJA_SUFFIX_RE.sub("*", target_table).strip()

            # 샤딩 판정은 실제 적재(classes/embulk_k8s_task_factory.py)와 동일 기준:
            #   - single_table 미지정 기본값은 False (task.py Job dataclass와 동일)
            #   - single_table=True 또는 mode=append 면 단일 테이블
            #   - 그 외(= 샤딩 적재)는 `<base>_YYYYMMDD` 로 적재되므로 target 을
            #     샤드 그룹(`<base>_*`)으로 정규화해야 bq_sharded_group 자산과 매칭된다.
            # (기존 default=True 는 factory 와 반대라, 플래그 없는 샤딩 테이블 전부가
            #  베이스명 target 으로 기록돼 embulk lineage 가 그래프에서 끊겨 있었음)
            single_table = _to_bool(task.get("single_table"), default=False)
            mode = _stringify(task.get("mode"))
            is_sharded = not (
                single_table
                or (mode or "").lower() == "append"
                or task.get("target_table")  # yml 명시 target 은 factory 가 그대로 사용
            )
            if is_sharded and isinstance(target_table, str) and not target_table.endswith("_*"):
                target_table = f"{target_table}_*"

            if not target_dataset:
                # DAG default도 없고 yml에도 없으면 row 생성 안 함
                continue

            rows.append(
                {
                    "config_path": rel_path,
                    "dag_id": yml.stem,
                    "service_code": meta.service_code,
                    "schedule_kind": meta.schedule_kind,
                    "source_secret_name": secret_name,
                    "source_db_alias": db_alias,
                    "source_table": source_table,
                    "target_project": target_project,
                    "target_dataset": target_dataset,
                    "target_table": target_table,
                    "full_scan": _to_bool(task.get("full_scan")),
                    "single_table": single_table,
                    "mode": mode,
                    "partitioning": _stringify(task.get("partitioning")),
                    "custom_query": _stringify(task.get("query")),
                    "yaml_hash": h,
                    "snapshot_date": snapshot.isoformat(),
                }
            )

        stats.yaml_files_parsed += 1

    stats.rows_emitted = len(rows)
    return rows, stats


def _to_bool(value, default=False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "y")
    return bool(value)


def load_db_alias_map(path: str | Path) -> dict[str, str]:
    """config/db_alias_map.yml 로더."""
    with open(path, "r", encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    return doc.get("secrets") or {}


def stats_summary(stats: ParseStats) -> str:
    """로깅용 요약 문자열."""
    return (
        f"yaml_total={stats.yaml_files_total} "
        f"parsed={stats.yaml_files_parsed} "
        f"rows={stats.rows_emitted} "
        f"skipped_gcs={len(stats.yaml_files_skipped_gcs)} "
        f"no_dag_py={len(stats.yaml_files_no_dag_py)} "
        f"unparseable_name={len(stats.yaml_files_unparseable_name)} "
        f"no_secret={len(stats.yaml_files_no_secret)} "
        f"multi_secret={len(stats.yaml_files_multi_secret)} "
        f"unmapped_secret={len(stats.yaml_files_unmapped_secret)} "
        f"no_default_dataset={len(stats.yaml_files_no_default_dataset)}"
    )
