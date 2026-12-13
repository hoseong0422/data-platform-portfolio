"""
Z017_discovery_catalog_daily

Discovery Agent v1 (BQ-first) — BigQuery 카탈로그 일일 수집.

C1 (BQ 메타/audit/lineage/컬럼이력)
+ C2 (Embulk configs/assets/lineage)
+ C3 (sqlglot 컬럼 lineage / Looker resolver / PII detector)

수집 범위:
  - catalog_audit_jobs            (전일 BQ audit log)
  - catalog_staging_assets        / catalog_assets         (자산 메타)
  - catalog_staging_columns       / catalog_columns        (컬럼 메타)
  - catalog_columns_history       (Q-Q B+D 하이브리드)
  - catalog_lineage               (bq_query / embulk / looker_query / bq_view_ref relation)
  - catalog_staging_embulk_configs / catalog_embulk_configs (C2)
  - catalog_assets                (embulk_job, mysql_table, looker_* 추가)
  - catalog_lineage_columns       (sqlglot 컬럼 단위 lineage; C3)
  - catalog_looker_resources      (Looker Studio 누적 메타; C3)
  - catalog_pii_patterns          (yml sync; C3)
  - catalog_pii_review            (PII 후보 검토 추적; C3)
  - catalog_staging_log_pipeline_{assets,edges,issues} → catalog_assets / catalog_lineage
                                  (로그 파이프라인: app_service / app_container / kafka_topic / gcs_path / es_index,
                                   relation service_owns / kafka_produce / logstash / kafka_connect / log_load)
  - catalog_assets.owners         (analytics-project 테이블·샤딩 그룹의 owner. Z018 이 만든 catalog_table_owners 이력 기준)

스코프:
  - 적재 프로젝트: analytics-project.data_catalog (catalog_*)
  - 수집 source:  SOURCE_PROJECTS = prod-project, analytics-project (둘 다 region us)
      analytics-project 는 비개발자 접근용 BQ 로 설계돼 prod-project 데이터를 authorized view 로만
      노출한다(`orgops_*` 전체가 뷰). 그래서 두 프로젝트를 함께 수집하고, 둘을 잇는 다리인
      뷰 lineage 를 task_parse_view_lineage 가 뷰 DDL 정적 파싱으로 매일 재생성한다.

후속 단계:
  - C4: MCP 서버 / Skill (DAG 외)

Airflow Variable (미설정 시 이 repo 내부 경로를 기본값으로 사용):
  - DISCOVERY_DATA_AIRFLOW_REPO_PATH : airflow-dags repo 클론 경로 (기본: 이 repo 루트)
  - DISCOVERY_DB_ALIAS_MAP_PATH      : db_alias_map.yml 경로 (기본: discovery/config/db_alias_map.yml)
  - DISCOVERY_PII_PATTERNS_PATH      : pii_patterns.yml 경로 (기본: discovery/config/pii_patterns.yml)

Airflow Connection:
  - kafka_ui_prd : kafka-ui API Key (password 필드). kafka-ui 는 Google OAuth 로 보호되고, DAG 는
                   X-API-Key 헤더로 호출한다. 키 발급·교체는 platform-repo kafka-ui/image/apikey-extension.
"""
from __future__ import annotations

import functools
import logging
import os
import re
import sys
from datetime import timedelta
import pendulum

from airflow import DAG
from airflow.models.baseoperator import cross_downstream
from airflow.providers.google.cloud.operators.bigquery import BigQueryInsertJobOperator
from airflow.providers.google.common.hooks.base_google import GoogleBaseHook

from kubernetes.client import models as k8s

from classes.airflow_compat import BaseHook, Variable, PythonOperator
from utils.slack_notifier import slack_failure_callback

# ──────────────────────────────────────────────────────────────────────────────
# 상수
# ──────────────────────────────────────────────────────────────────────────────
# 적재 위치 (catalog 출력)
CATALOG_PROJECT = "analytics-project"
CATALOG_DATASET = "data_catalog"
LOCATION        = "us"

# 수집 source 프로젝트. collect/* SQL 은 프로젝트마다 task 가 1개씩 생성된다.
#
# org-gifty / service-a-moves 는 analytics-project 뷰가 실제로 참조하는 소스라 포함했다 —
# analytics-project 뷰 67개의 참조처는 prod-project(59) 뿐 아니라 org-gifty(6) / service-a-moves(2)
# 가 섞여 있고, 수집하지 않으면 그쪽 소스가 메타데이터 없는 잎 노드로 남는다.
#
# 새 프로젝트 추가 시 체크리스트:
#   ① 수집 SA(GCP_CONN_ID)에 해당 프로젝트 roles/bigquery.resourceViewer(jobs.listAll)
#      + roles/bigquery.metadataViewer(tables.list/get) 부여
#   ② 데이터셋 리전 확인 — 아래 "리전 한계" 참고
#   ③ parsers/view_lineage.py 의 PROJECT_NUMBER_TO_ID 에 프로젝트 번호 등록
#
# 리전 한계(알려진 공백): collect SQL 의 INFORMATION_SCHEMA 경로가 `<proj>.region-us`
# 고정이라 **US 외 리전 데이터셋은 조용히 누락된다.** 실측(2026-08-03) 누락은
# `prod-project / asia-northeast1 (service-adb_tokyo)` 33 테이블뿐이고, 이건 의도된
# 리전이다. (같은 날 EU 에 잘못 생성돼 있던 `service-a-moves.google_ads_raw` 190 테이블은
# 오설정으로 확인돼 US 로 재생성됐다.) 해소하려면 수집 단위를 (프로젝트 × 리전)으로
# 넓혀야 해 task 수가 늘어난다 → 별도 과제.
#
# value = None 이면 프로젝트 전체 수집, 리스트면 그 데이터셋만 수집(allowlist).
SOURCE_PROJECTS: "dict[str, list[str] | None]" = {
    # 회사 데이터 BQ (원본)
    "prod-project":  None,
    # 비개발자 접근용 BQ. 다른 프로젝트를 authorized view 로 감싼다
    "analytics-project":           None,
    # analytics-project 뷰가 참조하는 소스 (app_analytics) + google_ads_raw
    "org-gifty":        None,
    "service-a-moves":  None,
    # service-a 쿼리가 상시 참조 (strategy_analytics / analytics_195902718)
    "service-b":         None,
    # google_ads_raw 만 수집. commerce_analytics(82k 테이블, 4.88TiB)는 service-a 에서
    # 참조되긴 하나 이번 범위에서 제외하기로 결정(2026-08-03) → 해당 lineage 는
    # dangling 엣지로만 남는다.
    "market-c-project": ["google_ads_raw"],
}

# 수집 대상에서 **빼는** 데이터셋. SOURCE_PROJECTS 의 allowlist(포함)와 방향이 반대다 —
# 프로젝트 전체(`None`)를 수집하면서 일부 데이터셋만 도려내야 할 때 쓴다.
#
# `prod-project.airflow_test` 는 Airflow DAG 의 테스트 적재용이라 운영 자산이 아니다.
# 카탈로그에 들어가면 Discovery MCP 의 검색·lineage 결과를 오염시킨다(2026-08-31 기준
# 자산 2,928 / 컬럼 39,835).
#
# ⚠️ 데이터셋 이름 **완전 일치**다. "이름에 test/temp/tmp 가 들어가면 제외" 같은 규칙도
#   검토했으나, 이름만으로는 운영 자산을 구분할 수 없어 채택하지 않았다 —
#   `rdspdb.dsp_imp_tmp_*`(30일 249 job, legacy 파이프라인이 상시 참조),
#   `ad_operation.ad_test`(30일 701 job, Redash 운영 대시보드) 처럼 이름만 임시인 실사용
#   자산이 7,800건 넘게 걸린다. 뺄 데이터셋은 여기에 하나씩 명시한다.
EXCLUDED_DATASETS: "dict[str, tuple[str, ...]]" = {
    "prod-project": ("airflow_test",),
}

# Embulk 적재 대상 프로젝트. 수집 대상(SOURCE_PROJECTS)과 다른 개념이라 별도 상수로 둔다 —
# Embulk 는 MySQL → prod-project 으로만 적재한다.
EMBULK_TARGET_PROJECT = "prod-project"

# 수집 SA 키를 담은 커넥션. 실제 주체는 discovery-mcp@analytics-project.iam.gserviceaccount.com 이다
# (2026-08-03 감사로그로 확인 — 이전 주석의 org-pm-hub-bigquery-writable 은 오기였다.
#  catalog_staging_assets/catalog_audit_jobs 적재 job 의 user_email 이 전부 discovery-mcp).
# 필요 권한:
#   - prod-project: roles/bigquery.resourceViewer + projects/.../roles/org.bigquery.editor
#   - analytics-project: roles/bigquery.jobUser + data_catalog 데이터셋 WRITER
#             + roles/bigquery.resourceViewer  (jobs.listAll — audit 수집)
#             + roles/bigquery.metadataViewer  (tables.list/get — 자산·컬럼·뷰 DDL 수집)
# BigQueryInsertJobOperator 는 이 커넥션 자격증명을, Python task 는 아래 _with_gcp_creds 데코레이터로
# 동일 커넥션 키를 ADC(GOOGLE_APPLICATION_CREDENTIALS)로 노출해 사용한다.
GCP_CONN_ID = "bq_org-ax"

# Slack 변경 알림 (신규 테이블 + 컬럼 변경 요약 1건/run)
SLACK_CONN_ID = "slack-ops-alert"
SLACK_CHANNEL = "ops-alert-test"

# target_date(audit/lineage/looker/scheduled_query): run 의 logical date(KST) 기준.
#   정시 daily run 은 기존 CURRENT_DATE-1 과 동일하나, 재실행/backfill 시 해당 run 의
#   날짜를 정확히 타깃 → 실패·누락 일자 self-heal (JOBS_BY_PROJECT 180일 보관 범위 내).
# snapshot_date(assets/columns): INFORMATION_SCHEMA 는 현재 시점 상태라 backdate 불가
#   (과거 일자로 라벨링하면 columns_diff_history 가 가짜 변경 생성) → CURRENT_DATE 유지.
TARGET_DATE_EXPR   = "DATE '{{ data_interval_start.in_timezone(\"Asia/Seoul\").strftime(\"%Y-%m-%d\") }}'"
SNAPSHOT_DATE_EXPR = "CURRENT_DATE('Asia/Seoul')"

DEFAULT_ARGS = {
    "owner": "platform-repo",
    "depends_on_past": False,
    "retries": 1,
    "retry_delay": timedelta(minutes=10),
    "on_failure_callback": slack_failure_callback,
    "params": {"slack_webhook_conn_id": "slack-ops-alert"},
}

SQL_ROOT = os.path.join("discovery", "sql")

STAGING_EMBULK_TABLE  = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_staging_embulk_configs"
PII_PATTERNS_TABLE    = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_pii_patterns"
LINEAGE_COLUMNS_TABLE = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_lineage_columns"
COLUMNS_TABLE         = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_columns"
AUDIT_TABLE           = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_audit_jobs"
ASSETS_TABLE          = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_assets"
LINEAGE_TABLE         = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_lineage"
STAGING_SQ_TABLE      = f"{CATALOG_PROJECT}.{CATALOG_DATASET}.catalog_staging_scheduled_queries"

# ── 로그 파이프라인 (Kafka 토픽 → Logstash·Jenkins / Kafka Connect → GCS·BQ·ES) ──────────
# VM 설정 스냅샷: Logstash·Jenkins VM 의 cron(discovery/vm_collector)이 매일 KST 02:00 에 올린다.
# 읽기 권한: 수집 SA(discovery-mcp@analytics-project)에 버킷 roles/storage.objectViewer.
VM_CONFIG_BUCKET = "platform-repo-configs"
VM_CONFIG_PREFIX = "discovery/vm_configs"
# Kafka Connect 클러스터 (서비스별로 늘어난다). Airflow 와 같은 GKE(ops-prd)의 kafka-connect
# 네임스페이스 서비스. 새 클러스터는 여기와 config/kafka_service_map.yml 의 connect_clusters 에 함께 추가.
KAFKA_CONNECT_CLUSTERS = (
    "kafka-connect-service-c-coupon",
    "kafka-connect-service-c-dsp",
    "kafka-connect-service-c-event",
    "kafka-connect-service-c-ads",
    "kafka-connect-service-c-ads-global",  # svcadm_*·mission_* 혼재 — 서비스는 prefix_rules 가 정한다
    "kafka-connect-service-c-partners",
    "kafka-connect-service-c-points",
    "kafka-connect-service-c-service-k",
    "kafka-connect-service-d",
    "kafka-connect-service-b",
    "kafka-connect-service-e",
    "kafka-connect-service-a",
    "kafka-connect-service-f",
    "kafka-connect-service-h",
    "kafka-connect-devops",  # 보안, 인프라 로그와 mcp_logs(2026-12-04 공용 kafka-connect 에서 이전) 등 여러 출처 - 서버군 근거로는 쓰지 않는다
    "kafka-connect-service-i",
    "kafka-connect-service-g",
    "kafka-connect-service-j",
    # kafka-connect-pilot 은 운영 커넥터를 병행 적재하는 시험 클러스터라 넣지 않는다(리니지 중복)
)
KAFKA_CONNECT_URL_TEMPLATE = "http://{name}.kafka-connect.svc.cluster.local:8083"
# 생산 컨테이너 샘플링(토픽 최근 메시지의 container_name) — 같은 GKE 의 kafka-ui REST
KAFKA_UI_URL = "http://kafka-ui.kafka-ui.svc.cluster.local:8080"
# kafka-ui API Key 를 담은 Connection (password). 없으면 헤더 없이 호출한다 — OAuth 가 켜져 있으면 task 가 실패한다
KAFKA_UI_CONN_ID = "kafka_ui_prd"
# Logstash kafka input 의 bootstrap 호스트 접두사 → Kafka 클러스터 이름(kafka-ui 표기)
KAFKA_HOST_MAP = {"data-prd-gce-kafka": "data-prd-kafka-cluster"}
CONNECT_KAFKA_CLUSTER = "data-prd-kafka-cluster"
# Jenkins·VM 의 bq load 실행 계정 — GCS→BQ 엣지의 user_email (Airflow 이관 후엔 그쪽 SA 로 바뀐다)
LOG_LOADER_EMAIL = "legacy-loader@prod-project.iam.gserviceaccount.com"

# task_parse_column_lineage 는 sqlglot 으로 asset 스키마 dict 를 메모리에 로드해 ~1.4GiB+ 사용한다.
# 기본 worker pod 는 resources 미지정(QoS BestEffort)이라 노드 메모리 압박 시 가장 먼저 evict 됨
# (2026-06-29 실제 eviction 발생: 노드 가용 메모리 부족 → 63% 진행 중 강제 종료, exit 137).
# request 2Gi → 메모리 여유 노드에 배치 + Burstable 승격, limit 3Gi → 카탈로그 성장 여유 확보.
# cpu limit 은 두지 않음 (긴 단일 sqlglot 파싱이 throttle 되지 않도록).
PARSE_LINEAGE_EXECUTOR_CONFIG = {
    "pod_override": k8s.V1Pod(
        spec=k8s.V1PodSpec(
            containers=[
                k8s.V1Container(
                    name="base",
                    resources=k8s.V1ResourceRequirements(
                        requests={"memory": "2Gi", "cpu": "500m"},
                        limits={"memory": "3Gi"},
                    ),
                )
            ]
        )
    )
}


# ──────────────────────────────────────────────────────────────────────────────
# 헬퍼
# ──────────────────────────────────────────────────────────────────────────────
# `${DATASET_FILTER:<컬럼식>}` → 데이터셋 allowlist 가 있으면 `AND <컬럼식> IN (...)`,
# 없으면 빈 문자열. 컬럼식을 토큰에 담는 이유는 SQL 마다 alias 가 달라서다
# (`table_schema` vs `c.table_schema`).
_DATASET_FILTER_RE = re.compile(r"\$\{DATASET_FILTER:([A-Za-z_][A-Za-z0-9_.]*)\}")
# audit 은 job 단위라 table_schema 컬럼이 없다 → 전용 토큰으로 따로 렌더링한다.
_DATASET_FILTER_AUDIT_TOKEN = "${DATASET_FILTER_AUDIT}"

# `${DATASET_EXCLUDE:<컬럼식>}` → EXCLUDED_DATASETS 에 그 프로젝트 항목이 있으면
# `AND <컬럼식> NOT IN ('a','b')`, 없으면 빈 문자열. DATASET_FILTER 와 같은 이유로
# 컬럼식을 토큰에 담는다(SQL 마다 alias 가 다름).
_DATASET_EXCLUDE_RE = re.compile(r"\$\{DATASET_EXCLUDE:([A-Za-z_][A-Za-z0-9_.]*)\}")

# `${EXCLUDED_ASSET_PREFIXES:<컬럼식>}` → `(STARTS_WITH(<컬럼식>, 'proj.ds.') OR ...)`.
# 정리(prune) SQL 전용 — 프로젝트 구분 없이 asset_id 하나로 대상을 식별한다.
# 제외 목록이 비면 `FALSE` 로 렌더링해 아무것도 지우지 않는다.
_EXCLUDED_ASSET_PREFIXES_RE = re.compile(
    r"\$\{EXCLUDED_ASSET_PREFIXES:([A-Za-z_][A-Za-z0-9_.]*)\}"
)


def _dataset_literals(datasets: "list[str]") -> str:
    # 값은 코드 상수(SOURCE_PROJECTS)에서만 오지만, 따옴표가 섞이면 SQL 이 깨지므로 방어.
    for d in datasets:
        if not re.fullmatch(r"[A-Za-z0-9_]+", d):
            raise ValueError(f"허용되지 않는 dataset 이름: {d!r}")
    return ", ".join(f"'{d}'" for d in datasets)


def _excluded_asset_prefixes() -> "list[str]":
    """EXCLUDED_DATASETS → `['proj.dataset.', ...]` asset_id 접두사 목록."""
    return [
        f"{proj}.{ds}."
        for proj, datasets in EXCLUDED_DATASETS.items()
        for ds in datasets
    ]


def _read_sql(
    path: str,
    *,
    source_project: str | None = None,
    datasets: "list[str] | None" = None,
    require_dataset_exclude: bool = False,
) -> str:
    """SQL 파일 로드 + 식별자 치환.

    `${SOURCE_PROJECT}` → 수집 대상 프로젝트 id.
    `${DATASET_FILTER:<컬럼>}` / `${DATASET_FILTER_AUDIT}` → 데이터셋 allowlist 조건.
    `${DATASET_EXCLUDE:<컬럼>}` → EXCLUDED_DATASETS 제외 조건 (allowlist 와 방향 반대).
    `${EXCLUDED_ASSET_PREFIXES:<컬럼>}` → 정리 SQL 이 쓰는 asset_id 접두사 조건.

    BQ 는 테이블 경로를 쿼리 변수로 받을 수 없어(`FROM @proj.region-us...` 불가) 식별자는
    치환할 수밖에 없다. 값 바인딩인 @target_date/@snapshot_date 와 구분하려고 ${} 표기를 쓴다.
    치환값은 코드 상수(SOURCE_PROJECTS)에서만 오고 외부 입력이 아니다.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    full = os.path.join(here, SQL_ROOT, path)
    with open(full, "r", encoding="utf-8") as f:
        sql = f.read()

    if source_project is not None:
        sql = sql.replace("${SOURCE_PROJECT}", source_project)
    elif "${SOURCE_PROJECT}" in sql:
        raise ValueError(f"{path} 에 ${{SOURCE_PROJECT}} 가 있는데 source_project 가 없음")

    # allowlist 가 지정됐는데 SQL 에 토큰이 없으면 **전체 수집으로 조용히 새어나간다** →
    # 치환이 실제로 일어났는지 세어서 0건이면 즉시 실패시킨다.
    n_generic = len(_DATASET_FILTER_RE.findall(sql))
    n_audit = sql.count(_DATASET_FILTER_AUDIT_TOKEN)
    if datasets:
        lits = _dataset_literals(datasets)
        sql = _DATASET_FILTER_RE.sub(lambda m: f"AND {m.group(1)} IN ({lits})", sql)
        sql = sql.replace(
            _DATASET_FILTER_AUDIT_TOKEN,
            "AND (destination_table.dataset_id IN ({lits})"
            " OR EXISTS (SELECT 1 FROM UNNEST(referenced_tables) r"
            " WHERE r.dataset_id IN ({lits})))".format(lits=lits),
        )
        if n_generic + n_audit == 0:
            raise ValueError(
                f"{path} 에 DATASET_FILTER 토큰이 없는데 allowlist({datasets})가 지정됨 "
                "— 필터가 적용되지 않아 프로젝트 전체가 수집된다"
            )
    else:
        sql = _DATASET_FILTER_RE.sub("", sql)
        sql = sql.replace(_DATASET_FILTER_AUDIT_TOKEN, "")

    # 제외 데이터셋(EXCLUDED_DATASETS). allowlist 와 같은 실패 양상 — 토큰이 빠지면 조건만
    # 조용히 사라지고 SQL 은 그대로 유효하다 → 반드시 걸려야 하는 SQL 은 호출 측이
    # require_dataset_exclude=True 로 강제한다.
    excluded = EXCLUDED_DATASETS.get(source_project or "", ())
    n_exclude = len(_DATASET_EXCLUDE_RE.findall(sql))
    if excluded:
        lits = _dataset_literals(list(excluded))
        sql = _DATASET_EXCLUDE_RE.sub(lambda m: f"AND {m.group(1)} NOT IN ({lits})", sql)
        if require_dataset_exclude and n_exclude == 0:
            raise ValueError(
                f"{path} 에 DATASET_EXCLUDE 토큰이 없는데 제외 데이터셋({excluded})이 지정됨 "
                "— 필터가 적용되지 않아 제외 대상이 그대로 수집된다"
            )
    else:
        sql = _DATASET_EXCLUDE_RE.sub("", sql)

    # 정리 SQL 전용: asset_id 접두사 조건. 제외 목록이 비면 FALSE (아무것도 지우지 않음).
    prefixes = _excluded_asset_prefixes()
    if prefixes:
        def _prefix_cond(m):
            col = m.group(1)
            return "(" + " OR ".join(f"STARTS_WITH({col}, '{p}')" for p in prefixes) + ")"
    else:
        def _prefix_cond(m):
            return "FALSE"
    sql = _EXCLUDED_ASSET_PREFIXES_RE.sub(_prefix_cond, sql)
    return sql


def _bq_op(task_id: str, sql: str) -> BigQueryInsertJobOperator:
    return BigQueryInsertJobOperator(
        task_id=task_id,
        gcp_conn_id=GCP_CONN_ID,
        location=LOCATION,
        project_id=CATALOG_PROJECT,
        configuration={"query": {"query": sql, "useLegacySql": False}},
        pool="bq_normal",
    )


def _wrap_with_dates(sql: str, *, with_target: bool = False, with_snapshot: bool = False) -> str:
    # 선언 변수명은 staging 의 snapshot_date/creation 컬럼과 충돌하지 않도록 `_` prefix 사용.
    # (BigQuery 는 `WHERE snapshot_date = snapshot_date` 처럼 동명 컬럼과 변수가 겹치면 컬럼을
    #  우선 바인딩해 스냅샷 필터가 무력화됨 → 전 스냅샷 매칭되는 잠복 버그였음)
    decls = []
    if with_target:
        decls.append(f"DECLARE _target_date DATE DEFAULT {TARGET_DATE_EXPR};")
    if with_snapshot:
        decls.append(f"DECLARE _snapshot_date DATE DEFAULT {SNAPSHOT_DATE_EXPR};")
    if not decls:
        return sql
    body = sql.replace("@target_date", "_target_date").replace("@snapshot_date", "_snapshot_date")
    return "\n".join(decls) + "\n" + body


def _with_gcp_creds(fn):
    """Python task 의 bare ADC(`bigquery.Client()`/DTS Client)가 GCP_CONN_ID 커넥션의
    SA 키를 쓰도록, 실행 동안 GOOGLE_APPLICATION_CREDENTIALS 를 커넥션 키파일로 노출한다.
    (worker KSA 가 Workload Identity 미바인딩이라 ADC 가 analytics-project 자격증명을 못 얻는 문제 해결)
    """
    @functools.wraps(fn)
    def wrapper(**context):
        with GoogleBaseHook(gcp_conn_id=GCP_CONN_ID).provide_gcp_credential_file_as_context():
            return fn(**context)
    return wrapper


# ──────────────────────────────────────────────────────────────────────────────
# C2 callable: Embulk parser → staging 테이블 INSERT
# ──────────────────────────────────────────────────────────────────────────────
@_with_gcp_creds
def _collect_embulk_configs(**context):
    """airflow-dags repo를 파싱해서 staging 테이블에 적재."""
    import pendulum
    from google.cloud import bigquery

    # parsers 모듈 import 경로 보강 (DAG 디렉토리 기준)
    here = os.path.dirname(os.path.abspath(__file__))
    discovery_root = os.path.join(here, "discovery")
    if discovery_root not in sys.path:
        sys.path.insert(0, discovery_root)

    from parsers.embulk_parser import build_rows, load_db_alias_map, stats_summary  # noqa: E402

    # DAG 가 airflow-dags repo 안에 있으므로 repo 루트(dags/prd 의 2단계 상위)가 기본값.
    repo_path = Variable.get(
        "DISCOVERY_DATA_AIRFLOW_REPO_PATH",
        os.path.abspath(os.path.join(here, "..", "..")),
    )
    alias_map_path = Variable.get(
        "DISCOVERY_DB_ALIAS_MAP_PATH",
        os.path.join(discovery_root, "config", "db_alias_map.yml"),
    )

    db_alias_map = load_db_alias_map(alias_map_path)
    # embulk_finalize.sql 이 _snapshot_date = CURRENT_DATE('Asia/Seoul') 로 필터하므로
    # staging 도 같은 기준(KST 오늘)으로 쓴다. 이전의 ds(data_interval_start)는 daily run
    # 에서 하루 전 날짜라 finalize 가 매일 0행 매칭됐다 (2026-06-24 dfa120d 의 스냅샷
    # 변수 섀도잉 수정으로 잠복이 풀리며 카탈로그가 6/23 상태로 동결됐던 원인).
    snapshot = pendulum.now("Asia/Seoul").date()

    rows, stats = build_rows(
        repo_root=repo_path,
        db_alias_map=db_alias_map,
        target_project=EMBULK_TARGET_PROJECT,
        snapshot_date=snapshot,
    )

    log = logging.getLogger("discovery.embulk_parser")
    log.info("Parser stats: %s", stats_summary(stats))
    if stats.yaml_files_skipped_gcs:
        log.info("Skipped GCS DAGs (v1 out-of-scope): %s", stats.yaml_files_skipped_gcs)
    if stats.yaml_files_unmapped_secret:
        log.warning("Unmapped secrets (db_alias_map.yml에 추가 필요): %s",
                    stats.yaml_files_unmapped_secret)
    if stats.yaml_files_multi_secret:
        log.warning("Multi-secret DAGs (v1: 첫 매치 사용): %s", stats.yaml_files_multi_secret)

    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)

    # 같은 snapshot_date 재실행을 위해 DELETE → INSERT
    delete_sql = f"""
    DELETE FROM `{STAGING_EMBULK_TABLE}`
    WHERE snapshot_date = DATE('{snapshot.isoformat()}');
    """
    client.query(delete_sql).result()

    if not rows:
        log.warning("No rows parsed; skipping staging insert.")
        context["ti"].xcom_push(key="rows", value=0)
        return

    table = client.get_table(STAGING_EMBULK_TABLE)
    errors = client.insert_rows_json(table, rows)
    if errors:
        raise RuntimeError(f"BQ insert errors: {errors[:5]}")
    log.info("Inserted %d rows into %s", len(rows), STAGING_EMBULK_TABLE)
    context["ti"].xcom_push(key="rows", value=len(rows))


# ──────────────────────────────────────────────────────────────────────────────
# 로그 파이프라인 callable: VM 설정 스냅샷 + Kafka Connect → staging 3종
# ──────────────────────────────────────────────────────────────────────────────
@_with_gcp_creds
def _collect_log_pipeline(**context):
    """VM(Logstash·Jenkins) 설정 스냅샷과 Kafka Connect 설정으로 로그 파이프라인 리니지를 조립한다.

    Connect 클러스터 일부가 응답하지 않아도 나머지로 staging 을 채운 뒤 task 를 실패시켜 retry 를
    유도한다(재실행은 오늘자 DELETE → load 라 멱등). 조립하지 못한 설정은 issues 테이블에 남는다.
    """
    from google.cloud import bigquery

    here = os.path.dirname(os.path.abspath(__file__))
    discovery_root = os.path.join(here, "discovery")
    for p in (discovery_root, os.path.join(discovery_root, "scripts")):
        if p not in sys.path:
            sys.path.insert(0, p)

    from collect_log_pipeline import build_rows, default_today, load_to_staging  # noqa: E402

    log = logging.getLogger("discovery.log_pipeline")
    try:
        kafka_ui_api_key = BaseHook.get_connection(KAFKA_UI_CONN_ID).password or None
    except Exception as e:  # noqa: BLE001 — Connection 미생성. 인증 없는 kafka-ui 에서는 키 없이도 동작한다
        log.warning("Connection %s 조회 실패(%s) — kafka-ui 를 API Key 없이 호출한다", KAFKA_UI_CONN_ID, type(e).__name__)
        kafka_ui_api_key = None
    today = default_today()
    rows = build_rows(
        today=today,
        bucket=VM_CONFIG_BUCKET,
        prefix=VM_CONFIG_PREFIX,
        connect_urls={c: KAFKA_CONNECT_URL_TEMPLATE.format(name=c) for c in KAFKA_CONNECT_CLUSTERS},
        kafka_host_map=KAFKA_HOST_MAP,
        connect_kafka_cluster=CONNECT_KAFKA_CLUSTER,
        loader_email=LOG_LOADER_EMAIL,
        service_map_path=os.path.join(discovery_root, "config", "kafka_service_map.yml"),
        kafka_ui_url=KAFKA_UI_URL,
        kafka_ui_api_key=kafka_ui_api_key,
    )
    log.info("log pipeline stats: %s", rows.stats)
    for issue in rows.issues:
        log.warning("log pipeline issue: %s", issue)

    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)
    counts = load_to_staging(client, f"{CATALOG_PROJECT}.{CATALOG_DATASET}", today, rows)
    log.info("staging rows: %s", counts)
    context["ti"].xcom_push(key="rows", value=counts)

    if not rows.assets:
        raise RuntimeError("로그 파이프라인 자산이 0건 — VM 스냅샷·Connect 수집이 모두 실패했다")
    unreachable = [i["host"] for i in rows.issues if i["kind"] == "connect_unreachable"]
    if unreachable:
        raise RuntimeError(f"Kafka Connect 응답 없음: {unreachable} (staging 은 나머지로 적재됨)")
    kafka_ui_down = [i["detail"] for i in rows.issues if i["kind"] == "kafka_ui_unavailable"]
    if kafka_ui_down:
        raise RuntimeError(f"kafka-ui 호출 실패: {kafka_ui_down[0]} (토픽 샘플링 없이 staging 적재됨)")


# ──────────────────────────────────────────────────────────────────────────────
# C2 callable: 예약쿼리 DTS config 수집 → catalog_staging_scheduled_queries INSERT
# ──────────────────────────────────────────────────────────────────────────────
@_with_gcp_creds
def _collect_scheduled_query_dts(**context):
    """DTS(prod-project/us) 예약쿼리 config → staging 적재 (오늘자 DELETE+INSERT)."""
    from datetime import date

    here = os.path.dirname(os.path.abspath(__file__))
    scripts_dir = os.path.join(here, "discovery", "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    from collect_scheduled_query_dts import build_rows, load_to_staging  # noqa: E402

    snapshot = date.fromisoformat(context["ds"])  # Airflow logical date(UTC); KST 일치 가정.
    rows = build_rows()
    n = load_to_staging(snapshot, rows)
    logging.getLogger("discovery.scheduled_query").info(
        "Loaded %d scheduled query DTS staging rows (snapshot=%s)", n, snapshot
    )
    context["ti"].xcom_push(key="rows", value=n)


# ──────────────────────────────────────────────────────────────────────────────
# C3 callable: PII patterns yml → BQ sync (멱등 truncate-load)
# ──────────────────────────────────────────────────────────────────────────────
@_with_gcp_creds
def _sync_pii_patterns(**context):
    from google.cloud import bigquery

    here = os.path.dirname(os.path.abspath(__file__))
    discovery_root = os.path.join(here, "discovery")
    if discovery_root not in sys.path:
        sys.path.insert(0, discovery_root)

    from parsers.pii_patterns_sync import load_patterns  # noqa: E402

    yml_path = Variable.get(
        "DISCOVERY_PII_PATTERNS_PATH",
        os.path.join(discovery_root, "config", "pii_patterns.yml"),
    )
    rows = load_patterns(yml_path)
    if not rows:
        raise RuntimeError(f"No PII patterns loaded from {yml_path}")

    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)
    # 매일 truncate-load로 단순화. 작은 테이블이므로 비용 무시 가능.
    client.query(f"TRUNCATE TABLE `{PII_PATTERNS_TABLE}`").result()

    table = client.get_table(PII_PATTERNS_TABLE)
    payload = [
        {
            **r,
            "updated_at": context["ts"],
        }
        for r in rows
    ]
    errors = client.insert_rows_json(table, payload)
    if errors:
        raise RuntimeError(f"BQ insert errors: {errors[:5]}")
    logging.getLogger("discovery.pii").info("Synced %d PII patterns", len(rows))


# ──────────────────────────────────────────────────────────────────────────────
# C3 callable: sqlglot 컬럼 lineage 파서 → catalog_lineage_columns INSERT
# ──────────────────────────────────────────────────────────────────────────────
@_with_gcp_creds
def _parse_column_lineage(**context):
    from datetime import datetime, timezone
    from google.cloud import bigquery

    here = os.path.dirname(os.path.abspath(__file__))
    discovery_root = os.path.join(here, "discovery")
    if discovery_root not in sys.path:
        sys.path.insert(0, discovery_root)

    from parsers.sqlglot_lineage import build_rows, stats_summary  # noqa: E402

    log = logging.getLogger("discovery.sqlglot")
    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)

    # 수집 대상 일자 = run 의 logical date(KST). 정시 run 은 전일과 동일하나, 재실행/backfill 시
    # 해당 run 의 날짜를 정확히 타깃 (operator 의 TARGET_DATE_EXPR 과 동일 기준).
    target_date = context["data_interval_start"].in_timezone("Asia/Seoul").strftime("%Y-%m-%d")

    # 1) 해당 일자 audit row 로드 (CTAS/MERGE/INSERT/UPDATE/CREATE_VIEW 등 dst 있는 statement)
    audit_q = f"""
    SELECT
      job_id, query_excerpt,
      project_id,
      STRUCT(
        destination_table.project_id AS project_id,
        destination_table.dataset_id AS dataset_id,
        destination_table.table_id   AS table_id
      ) AS destination_table
    FROM `{AUDIT_TABLE}`
    WHERE DATE(creation_time, 'Asia/Seoul') = DATE('{target_date}')
      AND destination_table.table_id IS NOT NULL
      AND statement_type IN (
        'CREATE_TABLE_AS_SELECT','MERGE','INSERT','UPDATE',
        'CREATE_TABLE','CREATE_VIEW','CREATE_MATERIALIZED_VIEW',
        'CREATE_OR_REPLACE_TABLE','CREATE_OR_REPLACE_VIEW'
      )  -- 'SCHEDULED_QUERY' 는 audit 유령값이라 제거(매칭 0건)
      AND query_excerpt IS NOT NULL
    """
    audit_rows = []
    for r in client.query(audit_q).result():
        audit_rows.append(
            {
                "job_id": r["job_id"],
                "query_excerpt": r["query_excerpt"],
                # 2-part 참조 보정 기준 프로젝트 (수집 source 가 2개 이상이라 필수)
                "project_id": r["project_id"],
                "destination_table": dict(r["destination_table"]) if r["destination_table"] else {},
            }
        )

    # 2) 컬럼 스키마 로드
    cols_q = f"SELECT asset_id, column_name FROM `{COLUMNS_TABLE}`"
    columns_by_asset: dict[str, list[str]] = {}
    for r in client.query(cols_q).result():
        columns_by_asset.setdefault(r["asset_id"], []).append(r["column_name"])

    # 3) 파싱
    lineage_rows, stats = build_rows(
        audit_rows=audit_rows, columns_by_asset=columns_by_asset
    )
    log.info("sqlglot lineage stats: %s", stats_summary(stats))

    if not lineage_rows:
        log.warning("No column lineage rows produced.")
        return

    # 4) idempotent 적재: 같은 target_date 의 기존 파싱 결과를 먼저 삭제 후 append.
    #    observed_at 은 파싱 시각이라 일자 기준으로 부적합 → evidence_job_id ↔ 해당 일자 audit job 으로 매칭.
    #    (재실행/backfill 시 중복 누적 방지)
    client.query(
        f"""
        DELETE FROM `{LINEAGE_COLUMNS_TABLE}`
        WHERE evidence_job_id IN (
          SELECT job_id FROM `{AUDIT_TABLE}`
          WHERE DATE(creation_time, 'Asia/Seoul') = DATE('{target_date}')
        )
        """
    ).result()

    table = client.get_table(LINEAGE_COLUMNS_TABLE)
    now_iso = datetime.now(tz=timezone.utc).isoformat()
    payload = [
        {
            "src_asset_id":    r.src_asset_id,
            "src_column":      r.src_column,
            "dst_asset_id":    r.dst_asset_id,
            "dst_column":      r.dst_column,
            "confidence":      r.confidence,
            "parser":          r.parser,
            "evidence_job_id": r.evidence_job_id,
            "observed_at":     now_iso,
        }
        for r in lineage_rows
    ]
    # streaming insert 대신 load job 으로 append — 직전 DELETE 한 행이 streaming buffer 에 남아
    # DML 이 막히는 문제를 피하고(멱등 재실행 안전), 적재 비용도 없음.
    load_job = client.load_table_from_json(
        payload,
        table,
        job_config=bigquery.LoadJobConfig(
            schema=table.schema,
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        ),
    )
    load_job.result()
    if load_job.errors:
        raise RuntimeError(f"BQ load errors: {load_job.errors[:5]}")
    log.info("Loaded %d column lineage rows (target_date=%s)", len(payload), target_date)


# ──────────────────────────────────────────────────────────────────────────────
# C1 callable: 뷰 DDL 정적 파싱 → catalog_lineage (relation='bq_view_ref')
# ──────────────────────────────────────────────────────────────────────────────
@_with_gcp_creds
def _parse_view_lineage(**context):
    """현재 뷰 정의(DDL)를 파싱해 뷰 → 소스테이블 엣지를 매일 재생성한다.

    transform/lineage.sql 은 audit 의 CREATE_VIEW 이벤트에만 의존하는데, 뷰는 한 번
    만들면 재생성되지 않아 전일 1일치 수집창에 거의 잡히지 않는다(도입 시점 실측:
    service-a 뷰 264개 중 inbound edge 보유 10개). analytics-project 는 service-a 데이터를
    authorized view 로만 노출하므로, 이 task 가 없으면 두 프로젝트가 그래프상 분리된다.

    입력은 catalog_assets.metadata.bq_ddl (assets staging 이 담아둔
    INFORMATION_SCHEMA.TABLES.ddl) — 별도 INFORMATION_SCHEMA 스캔이 없다.
    따라서 task_finalize_assets 이후에 실행되어야 한다.
    """
    from google.cloud import bigquery

    here = os.path.dirname(os.path.abspath(__file__))
    discovery_root = os.path.join(here, "discovery")
    if discovery_root not in sys.path:
        sys.path.insert(0, discovery_root)

    from parsers.view_lineage import RELATION, build_rows, stats_summary  # noqa: E402

    log = logging.getLogger("discovery.view_lineage")
    client = bigquery.Client(project=CATALOG_PROJECT, location=LOCATION)

    target_date = context["data_interval_start"].in_timezone("Asia/Seoul").strftime("%Y-%m-%d")

    views_q = f"""
    SELECT asset_id, JSON_VALUE(metadata, '$.bq_ddl') AS ddl
    FROM `{ASSETS_TABLE}`
    WHERE asset_type IN ('bq_view', 'bq_materialized_view')
      AND JSON_VALUE(metadata, '$.bq_ddl') IS NOT NULL
    """
    views = [{"asset_id": r["asset_id"], "ddl": r["ddl"]} for r in client.query(views_q).result()]

    # 뷰가 0건이면 자산 수집이 잘못된 것. 그대로 진행하면 아래 DELETE 만 실행돼
    # 기존 엣지가 조용히 사라지므로, 삭제 전에 멈춘다.
    if not views:
        raise RuntimeError(f"{ASSETS_TABLE} 에 뷰 자산이 0건 — 수집 실패 의심, 삭제 생략")

    rows, stats = build_rows(views)
    log.info("view lineage stats: %s", stats_summary(stats))

    # idempotent: 이 relation 의 해당 일자분만 재작성 (다른 relation/일자 미접촉).
    client.query(
        f"""
        DELETE FROM `{LINEAGE_TABLE}`
        WHERE relation = '{RELATION}'
          AND DATE(observed_at, 'Asia/Seoul') = DATE('{target_date}')
        """
    ).result()

    if not rows:
        log.warning("No view lineage edges produced.")
        return

    # observed_at 은 "이 일자 스냅샷에서 관측된 뷰 정의"라는 뜻 — 매일 전체 재적재된다.
    # 파티션 키라서 일자별로 그날의 뷰 구조 전체가 남고, 365일 뒤 자연 만료된다.
    observed_at = f"{target_date}T00:00:00+09:00"
    payload = [
        {
            "src_asset_id":    r.src_asset_id,
            "dst_asset_id":    r.dst_asset_id,
            "relation":        r.relation,
            "statement_type":  None,
            "user_email":      None,
            "evidence_job_id": None,
            "evidence_path":   None,
            "observed_at":     observed_at,
        }
        for r in rows
    ]
    table = client.get_table(LINEAGE_TABLE)
    # 직전 DELETE 행이 streaming buffer 에 걸리지 않도록 streaming insert 대신 load job 사용
    # (_parse_column_lineage 와 동일 이유).
    load_job = client.load_table_from_json(
        payload,
        table,
        job_config=bigquery.LoadJobConfig(
            schema=table.schema,
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        ),
    )
    load_job.result()
    if load_job.errors:
        raise RuntimeError(f"BQ load errors: {load_job.errors[:5]}")
    log.info("Loaded %d view lineage edges (target_date=%s)", len(payload), target_date)


# ──────────────────────────────────────────────────────────────────────────────
# Slack callable: 신규 BQ 테이블 + 컬럼 변경 요약 알림
# ──────────────────────────────────────────────────────────────────────────────
@_with_gcp_creds
def _notify_changes(**context):
    here = os.path.dirname(os.path.abspath(__file__))
    scripts_dir = os.path.join(here, "discovery", "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    from notify_catalog_changes import notify_catalog_changes  # noqa: E402

    notify_catalog_changes(
        project=CATALOG_PROJECT,
        location=LOCATION,
        source="bq",
        dag_id=context["dag"].dag_id,
        run_id=context["run_id"],
        slack_conn_id=SLACK_CONN_ID,
        channel=SLACK_CHANNEL,
    )


# ──────────────────────────────────────────────────────────────────────────────
# DAG
# ──────────────────────────────────────────────────────────────────────────────
with DAG(
    dag_id="Z017_discovery_catalog_daily",
    description="Discovery Agent v1 — BQ catalog daily collector (C1+C2+C3)",
    default_args=DEFAULT_ARGS,
    schedule="0 3 * * *",  # 매일 KST 03:00 (DAG tz=Asia/Seoul)
    start_date=pendulum.datetime(2026, 7, 1, tz="Asia/Seoul"),
    catchup=False,
    max_active_runs=1,
    tags=["discovery", "catalog", "v1", "C1", "C2", "C3"],
) as dag:

    # ── C1: BQ 수집 (SOURCE_PROJECTS 별로 task 1개씩) ─────────────────────────
    # 프로젝트별로 나눈 이유: ① 한 프로젝트의 권한/쿼터 오류가 다른 프로젝트 수집을
    # 막지 않고 ② 실패한 프로젝트만 재실행할 수 있으며 ③ 어느 프로젝트가 느린지
    # task 단위로 드러난다. 각 collect SQL 의 DELETE 는 프로젝트 범위로 좁혀져 있어
    # 동시 실행해도 서로의 적재분을 지우지 않는다.
    collect_audit_tasks = []
    collect_assets_tasks = []
    collect_columns_tasks = []

    for _proj, _datasets in SOURCE_PROJECTS.items():
        _suffix = _proj.replace("-", "_")

        collect_audit_tasks.append(_bq_op(
            task_id=f"task_collect_bq_audit__{_suffix}",
            sql=_wrap_with_dates(
                _read_sql("collect/bq_audit.sql", source_project=_proj, datasets=_datasets),
                with_target=True,
            ),
        ))

        collect_assets_tasks.append(_bq_op(
            task_id=f"task_collect_bq_assets_staging__{_suffix}",
            sql=_wrap_with_dates(
                _read_sql(
                    "collect/bq_assets_staging.sql",
                    source_project=_proj,
                    datasets=_datasets,
                    require_dataset_exclude=True,
                ),
                with_snapshot=True,
            ),
        ))

        collect_columns_tasks.append(_bq_op(
            task_id=f"task_collect_bq_columns_staging__{_suffix}",
            sql=_wrap_with_dates(
                _read_sql(
                    "collect/bq_columns_staging.sql",
                    source_project=_proj,
                    datasets=_datasets,
                    require_dataset_exclude=True,
                ),
                with_snapshot=True,
            ),
        ))

    # 하위 transform 은 "모든 프로젝트 수집 완료"를 전제로 한다 —
    # 특히 columns_finalize 는 staging 에 없는 컬럼을 삭제하므로, 일부 프로젝트만
    # 적재된 상태로 돌면 나머지 프로젝트 컬럼이 통째로 지워진다. 그래서 리스트 전체를
    # 선행 의존으로 걸고 기본 trigger_rule(all_success)을 유지한다.
    collect_audit = collect_audit_tasks
    collect_assets_staging = collect_assets_tasks
    collect_columns_staging = collect_columns_tasks

    diff_columns_history = _bq_op(
        task_id="task_diff_columns_history",
        sql=_wrap_with_dates(_read_sql("transform/columns_diff_history.sql"), with_snapshot=True),
    )

    finalize_columns = _bq_op(
        task_id="task_finalize_columns",
        sql=_wrap_with_dates(_read_sql("transform/columns_finalize.sql"), with_snapshot=True),
    )

    finalize_assets = _bq_op(
        task_id="task_finalize_assets",
        sql=_wrap_with_dates(_read_sql("transform/assets_finalize.sql"), with_snapshot=True),
    )

    finalize_asset_groups = _bq_op(
        task_id="task_finalize_asset_groups",
        sql=_read_sql("transform/asset_groups.sql"),
    )

    backfill_sharded_columns = _bq_op(
        task_id="task_backfill_sharded_group_columns",
        sql=_read_sql("transform/sharded_group_columns_backfill.sql"),
    )

    transform_lineage = _bq_op(
        task_id="task_transform_lineage",
        sql=_wrap_with_dates(_read_sql("transform/lineage.sql"), with_target=True),
    )

    # ── C2: Embulk 파서 ─────────────────────────────────────────────────────
    collect_embulk = PythonOperator(
        task_id="task_collect_embulk_configs",
        python_callable=_collect_embulk_configs,
        pool="bq_normal",
    )

    finalize_embulk = _bq_op(
        task_id="task_finalize_embulk_configs",
        sql=_wrap_with_dates(_read_sql("transform/embulk_finalize.sql"), with_snapshot=True),
    )

    embulk_assets = _bq_op(
        task_id="task_register_embulk_assets",
        sql=_read_sql("transform/embulk_assets.sql"),
    )

    embulk_lineage = _bq_op(
        task_id="task_transform_embulk_lineage",
        sql=_read_sql("transform/embulk_lineage.sql"),
    )

    # ── C2: 예약쿼리(scheduled query) DTS 수집 + 자산/lineage ───────────────────
    collect_sq_dts = PythonOperator(
        task_id="task_collect_scheduled_query_dts",
        python_callable=_collect_scheduled_query_dts,
        pool="bq_normal",
    )

    # transform: ① catalog_scheduled_queries ② catalog_assets MERGE ③ SQ lineage 보강.
    # with_target=True → ③ 의 @target_date(전일 audit) 주입.
    scheduled_query_assets = _bq_op(
        task_id="task_register_scheduled_query_assets",
        sql=_wrap_with_dates(_read_sql("transform/scheduled_query_assets.sql"), with_target=True),
    )

    # ── 로그 파이프라인: Kafka 토픽 → Logstash·Jenkins / Kafka Connect → GCS·BQ·ES ──
    # BQ 수집과 독립(입력이 GCS 스냅샷·Connect REST)이라 DAG 시작과 함께 돈다.
    collect_log_pipeline = PythonOperator(
        task_id="task_collect_log_pipeline",
        python_callable=_collect_log_pipeline,
        pool="bq_normal",
    )
    # catalog_assets MERGE + catalog_lineage 오늘자 교체 + 7일 미관측 자산 정리.
    finalize_log_pipeline = _bq_op(
        task_id="task_finalize_log_pipeline",
        sql=_wrap_with_dates(_read_sql("transform/log_pipeline_finalize.sql"), with_snapshot=True),
    )

    # ── owner: 생성자 이력(Z018) → catalog_assets.owners ────────────────────
    # analytics-project bq_table / bq_sharded_group 의 owners 와 metadata.owner_basis·owner_source 를 채운다.
    # 다른 writer 의 MERGE 가 metadata 를 매일 통째로 바꾸므로 그 뒤(체인의 끝)에서 매일 다시 넣는다.
    apply_owners = _bq_op(
        task_id="task_apply_owners",
        sql=_read_sql("transform/owners_from_history.sql"),
    )

    # ── C3: Looker / sqlglot / PII ─────────────────────────────────────────
    looker_resolver = _bq_op(
        task_id="task_resolve_looker",
        sql=_wrap_with_dates(_read_sql("transform/looker_resolver.sql"), with_target=True),
    )

    parse_column_lineage = PythonOperator(
        task_id="task_parse_column_lineage",
        python_callable=_parse_column_lineage,
        executor_config=PARSE_LINEAGE_EXECUTOR_CONFIG,
        pool="bq_normal",
    )

    # 뷰 DDL 정적 파싱 (relation='bq_view_ref'). 도입 시점 실측으로 뷰 331개 파싱에
    # 파싱 실패 0건 / 엣지 ~600건 수준이라 parse_column_lineage 같은 메모리 증설은 불필요.
    parse_view_lineage = PythonOperator(
        task_id="task_parse_view_lineage",
        python_callable=_parse_view_lineage,
        pool="bq_normal",
    )

    sync_pii_patterns = PythonOperator(
        task_id="task_sync_pii_patterns",
        python_callable=_sync_pii_patterns,
        pool="bq_normal",
    )

    detect_pii = _bq_op(
        task_id="task_detect_pii_candidates",
        sql=_read_sql("transform/pii_detect.sql"),
    )

    # ── 제외 데이터셋 정리 ───────────────────────────────────────────────────
    # 수집에서 걸러도 이미 적재된 자산은 UPSERT only 라 남고, collect 를 안 거치는
    # writer(예약쿼리·샤딩그룹)와 lineage 생성기가 매일 다시 만들어 넣는다 → 모든 writer
    # 뒤에서 정리한다. EXCLUDED_DATASETS 가 비면 아무것도 지우지 않는다.
    prune_excluded_datasets = _bq_op(
        task_id="task_prune_excluded_datasets",
        sql=_read_sql("transform/excluded_datasets_prune.sql"),
    )

    # ── Slack: 신규 테이블 + 컬럼 변경 요약 ──────────────────────────────────
    notify_changes = PythonOperator(
        task_id="task_notify_changes",
        python_callable=_notify_changes,
        trigger_rule="all_done",  # 일부 수집 실패해도 감지된 변경분은 알림
        pool="bq_normal",
    )

    # ── 의존성 ──────────────────────────────────────────────────────────────
    # collect_* 는 SOURCE_PROJECTS 개수만큼의 task 리스트다. Airflow 는 `list >> list`
    # 를 지원하지 않으므로 리스트 → 리스트 연결에는 cross_downstream 을 쓴다.
    # C1
    cross_downstream(collect_audit, [transform_lineage, diff_columns_history])
    collect_columns_staging >> diff_columns_history
    diff_columns_history >> finalize_columns
    collect_assets_staging >> finalize_assets

    # C2: 파서 → staging → finalize → assets/lineage
    # finalize_assets 이후 embulk_assets가 같은 catalog_assets에 MERGE 하므로 직렬화.
    collect_embulk >> finalize_embulk
    finalize_embulk >> embulk_assets
    finalize_assets >> embulk_assets    # catalog_assets MERGE 직렬화
    finalize_embulk >> embulk_lineage

    # 샤딩 그룹: 자산 MERGE 가 모두 끝난 뒤 마지막에 그룹 자산 + shard metadata patch
    embulk_assets >> finalize_asset_groups
    # 샤딩 그룹 컬럼 백필: 그룹 자산(asset_groups) + 샤드 컬럼(finalize_columns) 모두 필요
    [finalize_asset_groups, finalize_columns] >> backfill_sharded_columns

    # C3 Looker: audit + finalize_assets 이후 (catalog_assets에 looker_* MERGE 하므로 직렬화)
    collect_audit >> looker_resolver
    embulk_assets >> looker_resolver

    # C1 뷰 lineage: catalog_assets.metadata.bq_ddl 을 읽으므로 자산 MERGE 가 모두 끝난 뒤.
    # 샤딩 그룹 자산(`prefix_*`)이 있어야 와일드카드 참조가 dangling 없이 매칭되므로
    # finalize_asset_groups 이후로 둔다. catalog_lineage 만 쓰고 catalog_assets 는 읽기만
    # 하므로 scheduled_query_assets 의 MERGE 와 병렬로 돌아도 충돌하지 않는다.
    finalize_asset_groups >> parse_view_lineage

    # C2 예약쿼리: DTS staging + 전일 audit 필요. catalog_assets MERGE 는 다른 자산 writer
    # (finalize/embulk/asset_groups/looker) 이후 마지막으로 직렬화 → 동시 MERGE 충돌 방지.
    collect_sq_dts >> scheduled_query_assets
    collect_audit  >> scheduled_query_assets
    [looker_resolver, finalize_asset_groups] >> scheduled_query_assets

    # C3 sqlglot: audit + finalize_columns 이후 (스키마 lookup 위해 columns 최신 필요)
    collect_audit >> parse_column_lineage
    finalize_columns >> parse_column_lineage

    # C3 PII: pii_patterns sync + finalize_columns 이후
    finalize_columns >> detect_pii
    sync_pii_patterns >> detect_pii

    # 로그 파이프라인: catalog_assets MERGE·catalog_lineage DELETE 가 다른 writer 와 겹치면
    # BQ DML 동시성 충돌이 나므로 자산 writer 의 마지막(scheduled_query_assets)과 lineage 를
    # DELETE 하는 view lineage 뒤에 직렬로 둔다.
    collect_log_pipeline >> finalize_log_pipeline
    [scheduled_query_assets, parse_view_lineage] >> finalize_log_pipeline

    # owner: catalog_assets writer 직렬 체인의 끝. trigger_rule 은 기본값(all_success)을 유지한다 —
    # all_done 이면 상류가 실패했을 때 다른 catalog_assets writer 와 동시에 돌 수 있다.
    finalize_log_pipeline >> apply_owners

    # 제외 데이터셋 정리: catalog_assets / catalog_lineage / catalog_columns 에 쓰는
    # 모든 task 이후. 하나라도 빠지면 그 writer 가 넣은 행이 하루 동안 남는다.
    [
        backfill_sharded_columns,
        transform_lineage,
        embulk_assets,
        embulk_lineage,
        looker_resolver,
        scheduled_query_assets,
        parse_column_lineage,
        parse_view_lineage,
        detect_pii,
        finalize_log_pipeline,
        apply_owners,
    ] >> prune_excluded_datasets

    # Slack 알림: 신규 자산 + 샤딩 그룹핑(finalize_asset_groups: metadata.shard_group_id patch)
    # + 컬럼 변경(diff_columns_history) 적재 후. asset_groups 이후라야 샤드 노이즈 필터가 동작.
    [finalize_asset_groups, diff_columns_history] >> notify_changes
