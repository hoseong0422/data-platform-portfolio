
import base64
import re
from datetime import timedelta
from pathlib import Path

import pendulum
from airflow import DAG
from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
from airflow.providers.slack.hooks.slack_webhook import SlackWebhookHook
from kubernetes.client import models as k8s

from classes.airflow_compat import BaseHook, Variable, Secret, EmptyOperator, AirflowSkipException, PythonOperator
from classes import schema_select
from classes import gcs_archive


class _SoftFailKubernetesPodOperator(KubernetesPodOperator):
    """pod 가 실패해도 task 를 SKIPPED 로 표기 (실패 아님). always_success 용."""
    def execute(self, context):
        try:
            return super().execute(context)
        except Exception as e:
            self.log.warning(f"⚠️ task 실패 → SKIPPED 처리(always_success): {e}")
            raise AirflowSkipException(str(e))



class EmbulkDagFactory:
    KST = pendulum.timezone("Asia/Seoul")

    # ⚠️ EMBULK_IMAGE 는 Jinja 템플릿으로 주입한다 (Variable.get 을 쓰지 않는다).
    #    클래스 본문의 Variable.get 은 import 시점 = **DAG 파싱마다** 실행되어
    #    메타DB 를 조회한다. 이 factory 를 import 하는 DAG 이 43개라 파싱 사이클마다
    #    43회 쿼리가 발생했다. Airflow 공식 문서가 금지하는 top-level DB 접근이다.
    #    KPO 의 image 는 template_fields 라 아래 문자열을 두면 **태스크 실행 시점**에
    #    1회만 조회된다.
    #    var.value.get(key, default) 는 기존 Variable.get(key, "") 의 기본값 동작을,
    #    | trim 은 기존 .strip() 을 대체한다.
    CUSTOM_EMBULK_IMAGE = "{{ var.value.get('EMBULK_IMAGE', '') | trim }}"

    # GCS 아카이브 태스크 (classes/gcs_archive.py). 템플릿은 실행 시점에 렌더된다 (파싱 시 DB 접근 없음).
    ARCHIVE_POOL = "bq_gcs_archive"
    ARCHIVE_SHARD_DATE = "{{ data_interval_start.in_timezone('Asia/Seoul') | ds_nodash }}"
    ARCHIVE_SET_EXPIRATION = "{{ var.value.get('bq_gcs_archive_set_expiration', 'false') }}"

    EMBULK_CONFIG_MOUNT = k8s.V1VolumeMount(
        name="embulk-config-volume",
        mount_path="/app/config",
        read_only=True
    )

    @staticmethod
    def _generate_embulk_cmd(db_mount_path):
        return f"""
set -eu
export DB_HOST="$(cat {db_mount_path}/host)"
export DB_PORT="$(cat {db_mount_path}/port)"
export DB_USER="$(cat {db_mount_path}/user)"
export DB_PASSWORD="$(cat {db_mount_path}/password)"
export DB_DATABASE="$(cat {db_mount_path}/database)"
if [ -n "${{SCHEMA_B64:-}}" ]; then echo "$SCHEMA_B64" | base64 -d > /app/schema.json; fi
embulk run /app/config/job.yml.liquid
"""

    @staticmethod
    def _pick_conn_id(context, default_conn_id: str):
        params = context.get("params") or {}
        run_conf = getattr(context.get("dag_run"), "conf", {}) or {}
        return (
                params.get("slack_webhook_conn_id")
                or run_conf.get("slack_webhook_conn_id")
                or default_conn_id
        )

    @staticmethod
    def _send_slack_via_requests(message, conn_id):
        """Slack webhook 으로 실패 알림을 보낸다.

        ⚠️ URL 조립을 직접 하지 않고 SlackWebhookHook 에 맡긴다. 같은
           conn_type(slackwebhook) 인데도 Connection 마다 저장 형식이 달라
           (host 에 전체 URL vs password 에 토큰) 손수 조립하면 한쪽이 깨진다.
           Hook 은 password 에 '://' 가 있으면 그대로 URL 로, 없으면
           host + password 로 조립한다.
        """
        try:
            SlackWebhookHook(slack_webhook_conn_id=conn_id).send(text=message)
        except Exception as e:
            print(f"[SLACK_DEBUG] Slack webhook send error: {e}")

    # --- [메인 콜백 함수] ---
    @staticmethod
    def on_failure_slack(slack_conn_id='slack-ops-alert'):
        def callback(context):

            try:
                print(f"[SLACK_DEBUG] Callback started for task: {context.get('task_instance').task_id}")

                ti = context.get("ti") or context.get("task_instance")
                dag_id = context.get("dag").dag_id if context.get("dag") else "unknown"
                task_id = getattr(ti, "task_id", "unknown")

                # 1. HyperDX용 유닉스 타임스탬프 계산 (ms)
                start_time = ti.start_date or context.get('logical_date')
                end_time = ti.end_date or pendulum.now()

                start_time = pendulum.instance(start_time)
                end_time = pendulum.instance(end_time)

                start_ms = int(start_time.subtract(minutes=5).timestamp() * 1000)
                end_ms = int(end_time.add(minutes=5).timestamp() * 1000)

                # 3. KST 시간 포맷팅
                logical_date = context.get('logical_date') or pendulum.now()
                execution_time_kst = pendulum.instance(logical_date).in_timezone("Asia/Seoul").strftime('%Y-%m-%d %H:%M:%S')

                # 3. HyperDX Log URL 구성
                log_url = (
                    f"https://hyperdx.data.prd.example.com/dashboards/68f9e6fd39968b3fc16d236a"
                    f"?from={start_ms}&to={end_ms}"
                    f"&where=ResourceAttributes%5B%27k8s.pod.name%27%5D+LIKE+%27{dag_id.lower().replace('_', '-')}%25%27+"
                    f"AND+ResourceAttributes%5B%27k8s.container.name%27%5D=%27base%27+"
                    f"OR+ResourceAttributes%5B%27k8s.container.name%27%5D+LIKE+%27{task_id}%25%27"
                    f"&whereLanguage=sql"
                )

                # 4. 메시지 본문 작성 (사용자 포맷 기반)
                message = (
                    f":x: *Task Failed Alert*\n"
                    f"*DAG*: `{dag_id}`\n"
                    f"*Task*: `{task_id}`\n"
                    f"*Execution Time (KST)*: {execution_time_kst}\n"
                    f"*HyperDX Log*: <{log_url}|[View Logs]>\n"
                )

                # 5. 발송
                conn_id = EmbulkDagFactory._pick_conn_id(context, slack_conn_id)
                EmbulkDagFactory._send_slack_via_requests(message, conn_id)

            except Exception as e:
                print(f"[Slack Callback Error] {e}")

        return callback

    @classmethod
    def create_dag(cls,
                   dag_id,
                   schedule,
                   start_date,
                   dataset_info,
                   slack_conn_id,
                   db_secret_name,
                   db_mount_path,
                   slack_channel='',
                   partitioning=None,  # partitioning 파라미터 추가
                   tags=None,
                   custom_args=None,
                   always_success=False,  # True 면 task 실패해도 성공 표기
                   params=None,  # 수동 실행 시 입력받을 DAG params (Jinja 에서 {{ params.x }})
                   ):
        try:
            default_args = {
                'owner': 'airflow',
                'retries': 1,
                'retry_delay': timedelta(minutes=5),
                'on_failure_callback': cls.on_failure_slack(slack_conn_id),
            }

            if custom_args:
                default_args.update(custom_args)

            db_secret = Secret(deploy_type="volume", deploy_target=db_mount_path, secret=db_secret_name)

            run_cmd = cls._generate_embulk_cmd(db_mount_path)

            dag = DAG(
                dag_id=dag_id,
                default_args=default_args,
                schedule=schedule,
                start_date=start_date,
                catchup=False,
                tags=tags or [],
                max_active_tasks=18,
                params=params or {},
            )

            with dag:
                all_tasks = []
                for info in dataset_info:
                    manager = info['manager']
                    dataset_name = info['dataset']
                    table_prefix = info.get('prefix', '')

                    jobs = manager.get_jobs()

                    for _, job in enumerate(jobs):
                        task = cls._add_k8s_task(
                            dag=dag,
                            job=job,
                            dataset_name=dataset_name,
                            table_prefix=table_prefix,
                            db_secret=db_secret,
                            run_cmd=run_cmd,
                            always_success=always_success,
                        )
                        all_tasks.append(task)

                        archive_cfg = gcs_archive.resolve_archive_config(job, dataset_name, table_prefix)
                        if archive_cfg:
                            # done_gate 와는 연결하지 않는다: 아카이브 실패가 dq·downstream 을 막지 않게.
                            task >> cls._add_archive_task(dag, archive_cfg)

                done_gate = EmptyOperator(task_id='done_all_embulk_tasks')

                if all_tasks:
                    all_tasks >> done_gate

            return dag, done_gate
        except Exception as e:
            # 🚨 에러가 발생하면 DAG을 죽이지 않고, 에러 내용을 보여주는 Task를 만듭니다.
            import traceback
            err_msg = str(e).replace(" ", "_").replace(":", "-")  # Task ID 규칙 준수
            tb = traceback.format_exc()

            print(f"🔥 [FATAL ERROR] {tb}")  # 스케줄러 로그용

            # UI에서 바로 보이도록 에러 메시지로 Task 생성
            EmptyOperator(
                task_id=f"ERROR_OCCURRED_CHECK_LOGS",
                doc_md=f"### Critical Error during DAG parsing\n```\n{tb}\n```"
            )

    @classmethod
    def _add_archive_task(cls, dag, archive_cfg):
        """Embulk 샤드를 GCS Parquet 로 아카이브하는 PythonOperator (classes/gcs_archive.py)."""
        task_id = f"archive-{archive_cfg['dataset']}-{archive_cfg['archive_name']}".lower().replace("_", "-")
        task_id = re.sub(r"[^a-z0-9-]", "", task_id)[:58].strip("-")

        return PythonOperator(
            task_id=task_id,
            dag=dag,
            python_callable=gcs_archive.archive_shard_to_gcs,
            op_kwargs={
                **archive_cfg,
                "shard_date": cls.ARCHIVE_SHARD_DATE,
                "set_expiration": cls.ARCHIVE_SET_EXPIRATION,
            },
            pool=cls.ARCHIVE_POOL,
        )

    @classmethod
    def _add_k8s_task(cls, dag, job, dataset_name, table_prefix, db_secret, run_cmd, always_success=False):

        real_dataset_name = job.target_dataset if job.target_dataset else dataset_name

        raw_id = f"{real_dataset_name}-{job.source_table}"
        safe_id = raw_id.lower()
        safe_id = safe_id.replace('_', '-')

        safe_id = re.sub(r'[^a-z0-9-]', '', safe_id)
        safe_id = safe_id[:58].strip('-')

        prefix_part = f"{table_prefix}_" if table_prefix else ""

        query = job.query if job.query else (
            f"SELECT * FROM {job.source_table}" if job.full_scan else
            f"SELECT * FROM {job.source_table} WHERE created_at >= '{{{{ data_interval_start.in_timezone(\'Asia/Seoul\') | ds }}}} 00:00:00' "
            f"AND created_at < '{{{{ data_interval_end.in_timezone(\'Asia/Seoul\') | ds }}}} 00:00:00'"
        )
        if job.schema_file:
            # 위 query 를 그대로 서브쿼리로 두고 schema 파일의 컬럼만 SELECT 한다 (classes/schema_select.py).
            # schema_file 이 없는 job 은 위 query 를 그대로 쓴다.
            query = schema_select.apply(job, query)

        if job.target_table:
            bq_table = job.target_table
        
        # append 모드일 경우에도 항상 단일 테이블을 생성합니다.
        elif job.single_table or job.mode == 'append':
            bq_table = f"{prefix_part}{job.source_table}"
        else:
            bq_table = f"{prefix_part}{job.source_table}_{{{{ data_interval_start.in_timezone('Asia/Seoul') | ds_nodash }}}}"

        env_vars = {
            "DB_QUERY": query,
            "BQ_MODE": job.mode,
            "BQ_DATASET": real_dataset_name,
            "BQ_TABLE": bq_table,
            "BQ_PROJECT": job.target_project,
            "DB_TIMEZONE": job.db_timezone
        }

        if job.partitioning:
            env_vars["PARTITIONING_TYPE"] = job.partitioning.get("partitioning_type", "")
            env_vars["PARTITIONING_FIELD"] = job.partitioning.get("partitioning_field", "")
            if job.timestamp_partitioning:
                env_vars["TIMESTAMP_PARTITIONING"] = "true"

        if job.clustering:
            env_vars["CLUSTERING_FIELDS"] = ",".join(job.clustering)

        # BQ JSON 컬럼에 객체로 적재하려면 입력은 embulk json, 출력은 column_options type JSON 이어야 한다.
        # 둘 다 embulk-config 템플릿이 JSON_COLUMNS 로 렌더한다 (템플릿에 반영된 뒤에만 효과가 있다).
        if job.json_columns:
            env_vars["JSON_COLUMNS"] = ",".join(job.json_columns)

        if job.description:
            env_vars["TABLE_DESCRIPTION"] = job.description


        key = "job.yml.liquid"

        
        if job.schema_file:
            # DAG repo는 embulk task 파드에 마운트되지 않으므로, scheduler(=repo 마운트)에서
            # 파싱 시점에 스키마 JSON을 읽어 base64로 파드에 주입하고, run_cmd에서 /app/schema.json으로 복원한다.
            schemas_dir = Path(__file__).resolve().parent.parent / "schemas"
            schema_path = Path(job.schema_file)
            if not schema_path.is_absolute():
                schema_path = schemas_dir / job.schema_file
            schema_content = schema_path.read_text(encoding="utf-8")
            env_vars["SCHEMA_B64"] = base64.b64encode(schema_content.encode("utf-8")).decode("ascii")
            env_vars["SCHEMA_FILE"] = "/app/schema.json"



        # 공통 볼륨 설정
        EMBULK_CONFIG_VOLUME = k8s.V1Volume(
            name="embulk-config-volume",
            config_map=k8s.V1ConfigMapVolumeSource(
                name="embulk-config",
                items=[k8s.V1KeyToPath(key=key,
                                       path="job.yml.liquid")],
            ),
        )

        TASK_TOLERATIONS = [
            k8s.V1Toleration(
                key="workload", 
                operator="Equal", 
                value="airflow-task", 
                effect="NoSchedule"
            )
        ]

        TASK_NODE_SELECTOR = {
            "workload": "airflow-task",
        }
        
        # requests는 job에 선언된 값을 그대로 사용해 작은 task의 예약 리소스를 낮춘다.
        # limits는 최소 1 CPU / 1Gi로 보정해 작은 task에 제한된 여유 리소스를 제공한다.

        cpu = float(job.cpu)
        memory = float(job.memory)

        REQUESTS = {
            "cpu": cpu,
            "memory": f"{memory}Gi",
        }

        LIMITS = {
            "cpu": max(cpu, 1.0),
            "memory": f"{max(memory, 1.0)}Gi",
        }
        
        TASK_POOL = "db_normal" if cpu <= 1.0 and memory <= 1.0 else "db_high"

        operator_cls = _SoftFailKubernetesPodOperator if always_success else KubernetesPodOperator

        return operator_cls(
            task_id=safe_id,
            name=safe_id,
            base_container_name=safe_id,
            dag=dag,
            namespace='airflow-3',
            service_account_name='airflow-3-worker',  # [TICKET-097] WI: GSA prd-ops-airflow
            is_delete_operator_pod=True,
            image=cls.CUSTOM_EMBULK_IMAGE,
            cmds=["/bin/sh", "-c"],
            arguments=[run_cmd],
            secrets=[db_secret],
            env_vars=env_vars,
            container_resources=k8s.V1ResourceRequirements(
                requests=REQUESTS, 
                limits=LIMITS
            ),
            volumes=[EMBULK_CONFIG_VOLUME],
            volume_mounts=[cls.EMBULK_CONFIG_MOUNT],
            get_logs=True,
            in_cluster=True,
            node_selector=TASK_NODE_SELECTOR,
            tolerations=TASK_TOLERATIONS,
            pool=TASK_POOL
        )