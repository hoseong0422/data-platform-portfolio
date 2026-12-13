"""Airflow 2/3 호환 import 중앙화.
Airflow 3 완전 전환 후 이 파일의 except 분기 제거하고,
각 파일의 import를 정식 경로로 되돌리면 됨.
"""

from airflow import DAG
from airflow import __version__ as AIRFLOW_VERSION

# ── 버전 판정 (import 존재 여부가 아닌 버전 문자열 기준) ────────────────────────
IS_AIRFLOW_2 = AIRFLOW_VERSION.startswith("2.")

# ── 버전별 import 분기 ─────────────────────────────────────────────────────────
if IS_AIRFLOW_2:
    from airflow.operators.empty import EmptyOperator
    from airflow.operators.python import PythonOperator
    from airflow.kubernetes.secret import Secret
    from airflow.utils.task_group import TaskGroup
    from airflow.hooks.base import BaseHook
    from airflow.models import Variable
    from airflow.sensors.external_task import ExternalTaskSensor
    from airflow.datasets import Dataset as Asset
else:
    from airflow.providers.standard.operators.empty import EmptyOperator
    from airflow.providers.standard.operators.python import PythonOperator
    from airflow.providers.cncf.kubernetes.secret import Secret
    from airflow.sdk import TaskGroup
    from airflow.sdk import BaseHook
    from airflow.sdk import Variable
    from airflow.providers.standard.sensors.external_task import ExternalTaskSensor
    from airflow.sdk import Asset

# ── 버전 분기 불필요 — 사용처 통일 위해 재-export ────────────────
from airflow.exceptions import AirflowException
if IS_AIRFLOW_2:
    from airflow.exceptions import AirflowSkipException
else:
    # airflow.exceptions.AirflowSkipException 은 3.x 에서 deprecated (매 task 로그에 warning).
    from airflow.sdk.exceptions import AirflowSkipException
from airflow.providers.google.common.hooks.base_google import GoogleBaseHook
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from airflow.providers.slack.hooks.slack_webhook import SlackWebhookHook

__all__ = [
    "EmptyOperator", "PythonOperator", "Secret", "BaseHook", "TaskGroup",
    "Variable", "ExternalTaskSensor",
    "AirflowException", "AirflowSkipException",
    "GoogleBaseHook", "KubernetesPodOperator", "SlackWebhookHook",
    "IS_AIRFLOW_2", "AIRFLOW_VERSION", "DAG",
    "Asset"
]