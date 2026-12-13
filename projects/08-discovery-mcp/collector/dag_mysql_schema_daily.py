"""
Z016_discovery_mysql_schema_daily

Discovery Agent — MySQL 스키마 직접수집 자산화 (Q-Y).

17개 MySQL DB 의 information_schema 를 직접 읽어 `analytics-project.data_catalog` 카탈로그에
테이블/컬럼 자산 + 컬럼 lineage 를 적재한다. Z017(BQ/Embulk/Looker)와 별도 DAG —
스키마는 느리게 변하므로 일 1회 독립 실행 (DECISIONS.md Q-Y).

흐름:
  task_collect_mysql_schema  (KubernetesPodOperator)
      18 DB 스캔 → catalog_staging_mysql_assets / _columns (WRITE_TRUNCATE)
  task_mysql_assets_finalize / task_mysql_columns_finalize (BigQueryInsertJobOperator)
      staging → catalog_assets(mysql_table, desc=TABLE_COMMENT) / catalog_columns MERGE
  task_build_column_lineage  (PythonOperator)
      embulk edge 별 mysql 컬럼 ∩ bq 타겟 컬럼 이름매칭 → catalog_lineage_columns (mysql_embulk)

스코프:
  - 적재 프로젝트: analytics-project.data_catalog
  - 수집 source : 17 MySQL DB (ops-prd `airflow` ns secret)

⚠️ 운영 전제 (배포 시 확인):
  - 수집 pod 인증: Workload Identity — KSA `airflow-3-worker` → GSA `prd-ops-airflow`(analytics-project write). TICKET
  - 수집 스크립트는 ConfigMap `DISCOVERY_MYSQL_SCRIPT_CONFIGMAP` 로 주입 (repo 스크립트와 동기화 필요).
    운영 권장: collect_mysql_schema.py 를 베이크한 전용 이미지로 전환 (runtime pip install 제거).
  - finalize(BigQueryInsertJobOperator) / lineage·notify(PythonOperator) 는 키 없는 커넥션 `gcp_wi`
    → Workload Identity(KSA airflow-3-worker → GSA prd-ops-airflow, analytics-project dataEditor·jobUser). TICKET
    Python task 의 _with_gcp_creds 는 커넥션에 키가 없으면 아무것도 바꾸지 않아 ADC(WI)를 그대로 쓴다.

Airflow Variable:
  - DISCOVERY_MYSQL_COLLECTOR_IMAGE   : 수집 pod 이미지 (기본 python:3.11-slim + runtime pip)
  - DISCOVERY_MYSQL_SCRIPT_CONFIGMAP  : 수집 스크립트 ConfigMap 이름 (기본 discovery-mysql-collect-script)
"""
from __future__ import annotations

import functools
import logging
import os
import sys
from datetime import timedelta
import pendulum

from classes.airflow_compat import (
    DAG,
    GoogleBaseHook,
    KubernetesPodOperator,
    PythonOperator,
    Secret,
    Variable,
)
from utils.slack_notifier import slack_failure_callback
from airflow.providers.google.cloud.operators.bigquery import BigQueryInsertJobOperator

from kubernetes.client import models as k8s

# ──────────────────────────────────────────────────────────────────────────────
# 상수
# ──────────────────────────────────────────────────────────────────────────────
CATALOG_PROJECT = "analytics-project"
CATALOG_DATASET = "data_catalog"
LOCATION        = "US"
# TICKET 키 없는 커넥션 → WI(GSA prd-ops-airflow). 이 DAG 는 analytics-project.data_catalog 만 읽고 쓴다.
# BigQueryInsertJobOperator 와 Python task(_with_gcp_creds 데코레이터)가 공통 사용. 롤백 = "bq_org-ax"
GCP_CONN_ID     = "gcp_wi"

# Slack 변경 알림 (신규 MySQL 테이블 + 컬럼 변경 요약 1건/run)
SLACK_CONN_ID   = "slack-ops-alert"
SLACK_CHANNEL   = "ops-alert-test"

# ⚠️ Airflow 3 검증 환경(airflow-3 네임스페이스) 기준. embulk_k8s_task_factory 와 동일하게
#    하드코딩돼 있으므로, 운영 머지 시 factory 와 함께 원복하거나 env 방식으로 바꿀 것.
NAMESPACE       = "airflow-3"
SECRETS_DIR     = "/db-secrets"
SCRIPT_MOUNT    = "/script"

SQL_ROOT = os.path.join("discovery", "sql")

SNAPSHOT_DATE_EXPR = "CURRENT_DATE('Asia/Seoul')"

# alias → airflow ns 의 DB 자격증명 secret 이름 (config/db_alias_map.yml)
# legacy_db 는 수집 대상에서 제외 (2026-08-25, 운영 결정 — 더 이상 수집 대상 아님).
# 제외 전까지 information_schema 조회가 (2013, 'Lost connection') 로 매일 실패했고,
# collect 스크립트가 exit 3 을 반환해 downstream finalize 전체가 upstream_failed 였다
# (2026-08-18 ~ 08-24, 카탈로그 7일 정지).
DB_SECRETS = {
    # 실제 값은 DB 17개. 공개용으로 예시만 남긴다.
    "orders_db":   "orders-db-credentials",
    "payments_db": "payments-db-credentials",
    "events_db":   "events-db-credentials",
}

DEFAULT_ARGS = {
    "owner": "platform-repo",
    "depends_on_past": False,
    "retries": 1,
    "retry_delay": timedelta(minutes=10),
    "on_failure_callback": slack_failure_callback,
    "params": {"slack_webhook_conn_id": "slack-ops-alert"},
}


# ──────────────────────────────────────────────────────────────────────────────
# 헬퍼
# ──────────────────────────────────────────────────────────────────────────────
def _read_sql(path: str) -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, SQL_ROOT, path), "r", encoding="utf-8") as f:
        return f.read()


def _wrap_with_snapshot(sql: str) -> str:
    # 선언 변수명은 staging 의 snapshot_date 컬럼과 충돌하지 않도록 `_` prefix 사용
    # (`WHERE snapshot_date = snapshot_date` 시 BigQuery 가 컬럼을 우선 바인딩해 필터 무력화됨).
    decl = f"DECLARE _snapshot_date DATE DEFAULT {SNAPSHOT_DATE_EXPR};\n"
    return decl + sql.replace("@snapshot_date", "_snapshot_date")


def _bq_op(task_id: str, sql: str) -> BigQueryInsertJobOperator:
    return BigQueryInsertJobOperator(
        task_id=task_id,
        gcp_conn_id=GCP_CONN_ID,
        location=LOCATION,
        project_id=CATALOG_PROJECT,
        configuration={"query": {"query": sql, "useLegacySql": False}},
        pool="bq_normal",
    )


def _with_gcp_creds(fn):
    """Python task 의 bare ADC(`bigquery.Client()`)가 GCP_CONN_ID 커넥션의 SA 키를 쓰도록 (키가 없으면 그대로 ADC=WI),
    실행 동안 GOOGLE_APPLICATION_CREDENTIALS 를 커넥션 키파일로 노출한다.
    (원래 worker KSA 가 WI 미바인딩이던 시절 키를 ADC 로 노출하려고 만든 것. 키 없는 커넥션이면 no-op)
    """
    @functools.wraps(fn)
    def wrapper(**context):
        with GoogleBaseHook(gcp_conn_id=GCP_CONN_ID).provide_gcp_credential_file_as_context():
            return fn(**context)
    return wrapper


@_with_gcp_creds
def _build_column_lineage(**context):
    """scripts/build_mysql_embulk_lineage.py 를 worker 에서 실행 (커넥션 SA → ADC)."""
    here = os.path.dirname(os.path.abspath(__file__))
    scripts_dir = os.path.join(here, "discovery", "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    import build_mysql_embulk_lineage as lineage  # noqa: E402

    rc = lineage.main([])  # 실제 적재 (dry-run 아님)
    if rc != 0:
        raise RuntimeError(f"mysql_embulk lineage build 실패 (rc={rc})")
    logging.getLogger("discovery.mysql_lineage").info("컬럼 lineage 적재 완료")


@_with_gcp_creds
def _notify_changes(**context):
    """신규 MySQL 테이블 + 컬럼 변경 요약 Slack 알림."""
    here = os.path.dirname(os.path.abspath(__file__))
    scripts_dir = os.path.join(here, "discovery", "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    from notify_catalog_changes import notify_catalog_changes  # noqa: E402

    notify_catalog_changes(
        project=CATALOG_PROJECT,
        location=LOCATION,
        source="mysql",
        dag_id=context["dag"].dag_id,
        run_id=context["run_id"],
        slack_conn_id=SLACK_CONN_ID,
        channel=SLACK_CHANNEL,
    )


# ──────────────────────────────────────────────────────────────────────────────
# DAG
# ──────────────────────────────────────────────────────────────────────────────
with DAG(
    dag_id="Z016_discovery_mysql_schema_daily",
    description="Discovery Agent — MySQL information_schema 직접수집 자산화 (Q-Y)",
    default_args=DEFAULT_ARGS,
    schedule="0 4 * * *",  # 매일 KST 04:00 (DAG tz=Asia/Seoul, Z017 KST 03:00 이후)
    start_date=pendulum.datetime(2026, 7, 1, tz="Asia/Seoul"),
    catchup=False,
    max_active_runs=1,
    tags=["discovery", "catalog", "mysql", "schema", "Q-Y"],
) as dag:

    # ── 수집 (KubernetesPodOperator) ────────────────────────────────────────
    collector_image = Variable.get("DISCOVERY_MYSQL_COLLECTOR_IMAGE", "python:3.11-slim")
    script_configmap = Variable.get(
        "DISCOVERY_MYSQL_SCRIPT_CONFIGMAP", "discovery-mysql-collect-script"
    )

    # DB secret 17개 (volume mount). BQ 인증은 Workload Identity(KSA airflow-3-worker)
    db_secrets = [
        Secret(deploy_type="volume", deploy_target=f"{SECRETS_DIR}/{alias}", secret=secret_name)
        for alias, secret_name in DB_SECRETS.items()
    ]

    script_volume = k8s.V1Volume(
        name="collect-script",
        config_map=k8s.V1ConfigMapVolumeSource(name=script_configmap),
    )
    script_mount = k8s.V1VolumeMount(name="collect-script", mount_path=SCRIPT_MOUNT, read_only=True)

    collect_cmd = (
        "set -e; "
        "pip install --no-cache-dir pymysql 'google-cloud-bigquery>=3' >/tmp/pip.log 2>&1 "
        "|| (cat /tmp/pip.log; exit 1); "
        f"python {SCRIPT_MOUNT}/collect_mysql_schema.py --secrets-dir={SECRETS_DIR}"
    )

    collect = KubernetesPodOperator(
        task_id="task_collect_mysql_schema",
        name="discovery-mysql-collect",
        namespace=NAMESPACE,
        service_account_name="airflow-3-worker",  # TICKET WI: GSA prd-ops-airflow
        image=collector_image,
        cmds=["/bin/sh", "-c"],
        arguments=[collect_cmd],
        secrets=db_secrets,
        env_vars={
            "CATALOG_PROJECT": CATALOG_PROJECT,
            "CATALOG_DATASET": CATALOG_DATASET,
            "CATALOG_LOCATION": LOCATION,
        },
        volumes=[script_volume],
        volume_mounts=[script_mount],
        container_resources=k8s.V1ResourceRequirements(
            requests={"cpu": "500m", "memory": "1Gi"},
            limits={"cpu": "1", "memory": "2Gi"},
        ),
        get_logs=True,
        in_cluster=True,
        is_delete_operator_pod=True,
        pool="bq_normal",
    )

    # ── finalize MERGE (BigQuery) ───────────────────────────────────────────
    finalize_assets = _bq_op(
        task_id="task_mysql_assets_finalize",
        sql=_wrap_with_snapshot(_read_sql("transform/mysql_assets_finalize.sql")),
    )
    finalize_columns = _bq_op(
        task_id="task_mysql_columns_finalize",
        sql=_wrap_with_snapshot(_read_sql("transform/mysql_columns_finalize.sql")),
    )

    # ── 컬럼 변경 diff (finalize 가 catalog_columns 를 덮어쓰기 "전"에 실행) ──
    diff_mysql_columns = _bq_op(
        task_id="task_mysql_columns_diff_history",
        sql=_wrap_with_snapshot(_read_sql("transform/mysql_columns_diff_history.sql")),
    )

    # ── 컬럼 lineage (Python, sqlglot 리졸브 + 이름매칭) ─────────────────────
    column_lineage = PythonOperator(
        task_id="task_build_column_lineage",
        python_callable=_build_column_lineage,
        pool="bq_normal",
    )

    # ── Slack: 신규 MySQL 테이블 + 컬럼 변경 요약 ────────────────────────────
    notify_changes = PythonOperator(
        task_id="task_notify_changes",
        python_callable=_notify_changes,
        trigger_rule="all_done",  # 일부 단계 실패해도 감지된 변경분은 알림
        pool="bq_normal",
    )

    # ── 의존성 ──────────────────────────────────────────────────────────────
    collect >> finalize_assets
    # diff 는 staging(오늘) vs catalog_columns(어제) 비교 → finalize_columns 보다 먼저.
    collect >> diff_mysql_columns >> finalize_columns
    # lineage 는 mysql 컬럼이 catalog_columns 에 들어간 뒤 (src 컬럼 lookup)
    finalize_columns >> column_lineage
    # 알림: 신규 자산(finalize_assets) + 컬럼 변경(diff_mysql_columns) 적재 후
    [finalize_assets, diff_mysql_columns] >> notify_changes
