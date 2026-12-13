"""execute_sql 실제 실행 잡의 job label 과 감사 결과의 job_id/location 테스트.

- 실제 실행 잡에만 `source=bq-mcp` 라벨이 붙고 dry-run 잡에는 붙지 않는다.
- 라벨 값은 BigQuery 규칙(소문자, 숫자, `_`, `-`, 63자)에 맞게 정규화된다.
- 잡이 만들어졌으면 성공, 오류 모두 `tool_result` 에 job_id/location 이 남고,
  사용자 응답에는 내부 키가 남지 않는다.
"""

import json
import unittest
from unittest.mock import patch

from google.api_core import exceptions as gexc

import bigquery_client
import server
from bigquery_client import (
    JOB_ID_KEY,
    JOB_LOCATION_KEY,
    BigQueryClient,
    job_labels,
    normalize_label_value,
)
from config import settings

_QUERY = "SELECT event_date FROM `analytics-project.analytics.metrics_dau_mau`"


class _FakeTableRef:
    def __init__(self, project, dataset_id, table_id):
        self.project = project
        self.dataset_id = dataset_id
        self.table_id = table_id


class _FakeField:
    def __init__(self, name, field_type, mode="NULLABLE"):
        self.name = name
        self.field_type = field_type
        self.mode = mode


class _FakeDryJob:
    statement_type = "SELECT"
    total_bytes_processed = 1024
    referenced_tables = [_FakeTableRef("analytics-project", "analytics", "metrics_dau_mau")]
    schema = [_FakeField("event_date", "DATE")]


class _FakeRow:
    def __init__(self, data):
        self._data = data

    def items(self):
        return self._data.items()


class _FakeRows(list):
    total_rows = 1
    schema = [_FakeField("event_date", "DATE")]


class _FakeRunJob:
    def __init__(self, error=None, job_id="job_abc123", location="asia-northeast3"):
        self.job_id = job_id
        self.location = location
        self._error = error

    def result(self, max_results=None):
        if self._error:
            raise self._error
        return _FakeRows([_FakeRow({"event_date": "2026-12-10"})])


class _FakeClient:
    def __init__(self, run_job=None, dry_job=None):
        self._run_job = run_job
        self._dry_job = dry_job or _FakeDryJob()
        self.configs = []

    def query(self, query, job_config=None, location=None):
        self.configs.append(job_config)
        if job_config.dry_run:
            return self._dry_job
        if self._run_job is None:
            raise AssertionError("실제 실행 job이 준비되지 않았는데 실행 경로가 호출됨")
        return self._run_job

    @property
    def dry_configs(self):
        return [c for c in self.configs if c.dry_run]

    @property
    def run_configs(self):
        return [c for c in self.configs if not c.dry_run]


class _SettingsMixin:
    def _patch_settings(self):
        patches = [
            patch.object(settings, "allowed_project_ids", "analytics-project"),
            patch.object(settings, "allowed_dataset_ids", ""),
            patch.object(settings, "disallowed_dataset_ids", ""),
            patch.object(settings, "query_max_bytes_billed", 0),
            patch.object(settings, "query_price_per_tib_usd", 6.25),
            patch.object(settings, "default_location", ""),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])


class LabelNormalizeTest(unittest.TestCase):
    def test_default_labels(self):
        self.assertEqual(job_labels(), {"source": "bq-mcp"})

    def test_lowercase_and_replace_invalid_chars(self):
        self.assertEqual(normalize_label_value("Claude.AI Web/1.0"), "claude_ai_web_1_0")
        self.assertEqual(normalize_label_value("한글-값"), "__-_")

    def test_truncate_to_63(self):
        self.assertEqual(len(normalize_label_value("a" * 100)), 63)

    def test_empty_and_none(self):
        self.assertEqual(normalize_label_value(""), "")
        self.assertEqual(normalize_label_value(None), "")

    def test_labels_are_normalized_and_empty_key_dropped(self):
        with patch.object(bigquery_client, "JOB_LABELS", {"Source": "BQ MCP", "": "x"}):
            self.assertEqual(job_labels(), {"source": "bq_mcp"})


class ExecuteSqlJobLabelTest(_SettingsMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._patch_settings()

    async def _run(self, client, dry_run=False):
        with patch.object(BigQueryClient, "_client", return_value=client):
            return await BigQueryClient.execute_sql(None, _QUERY, "analytics-project", 1000, dry_run=dry_run)

    async def test_real_run_job_has_label_and_dry_run_does_not(self):
        client = _FakeClient(run_job=_FakeRunJob())
        await self._run(client)

        self.assertEqual(len(client.run_configs), 1)
        self.assertEqual(client.run_configs[0].labels, {"source": "bq-mcp"})
        self.assertEqual(len(client.dry_configs), 1)
        self.assertFalse(client.dry_configs[0].labels)

    async def test_success_result_carries_internal_job_keys(self):
        result = await self._run(_FakeClient(run_job=_FakeRunJob()))

        self.assertNotIn("error", result)
        self.assertEqual(result[JOB_ID_KEY], "job_abc123")
        self.assertEqual(result[JOB_LOCATION_KEY], "asia-northeast3")

    async def test_error_after_job_created_keeps_job_id(self):
        run_job = _FakeRunJob(error=gexc.BadRequest("Resources exceeded"))
        result = await self._run(_FakeClient(run_job=run_job))

        self.assertIn("error", result)
        self.assertEqual(result["_status"], "error")
        self.assertEqual(result[JOB_ID_KEY], "job_abc123")
        self.assertEqual(result[JOB_LOCATION_KEY], "asia-northeast3")

    async def test_dry_run_has_no_job_keys(self):
        client = _FakeClient()
        result = await self._run(client, dry_run=True)

        self.assertTrue(result["dry_run"])
        self.assertNotIn(JOB_ID_KEY, result)
        self.assertNotIn(JOB_LOCATION_KEY, result)
        self.assertEqual(client.run_configs, [])

    async def test_denied_before_run_has_no_job_keys(self):
        class _InsertJob(_FakeDryJob):
            statement_type = "INSERT"

        result = await self._run(_FakeClient(dry_job=_InsertJob()))

        self.assertEqual(result["_status"], "denied")
        self.assertNotIn(JOB_ID_KEY, result)


class ExecuteSqlAuditJobIdTest(_SettingsMixin, unittest.IsolatedAsyncioTestCase):
    """server.execute_sql 도구 경로: 감사 결과에 job_id/location, 응답에는 없음."""

    def setUp(self):
        self._patch_settings()
        self.records = []
        patches = [
            patch.object(server, "_get_credentials", self._fake_credentials),
            patch.object(server.audit_publisher, "publish", self.records.append),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])

    @staticmethod
    async def _fake_credentials():
        return "user.name@example.com", None

    async def _call_tool(self, client, dry_run=False):
        with patch.object(BigQueryClient, "_client", return_value=client):
            text = await server.execute_sql(_QUERY, project_id="analytics-project", dry_run=dry_run)
        results = [r for r in self.records if r["event"] == "tool_result"]
        self.assertEqual(len(results), 1)
        return json.loads(text), results[0]

    def _assert_no_job_keys_in_response(self, response):
        for key in (JOB_ID_KEY, JOB_LOCATION_KEY, "job_id", "location", "_status"):
            self.assertNotIn(key, response)

    async def test_success_audit_has_job_id(self):
        response, record = await self._call_tool(_FakeClient(run_job=_FakeRunJob()))

        self.assertEqual(record["status"], "success")
        self.assertEqual(record["job_id"], "job_abc123")
        self.assertEqual(record["location"], "asia-northeast3")
        self.assertEqual(response["row_count"], 1)
        self._assert_no_job_keys_in_response(response)

    async def test_error_audit_has_job_id(self):
        run_job = _FakeRunJob(error=gexc.BadRequest("Resources exceeded"))
        response, record = await self._call_tool(_FakeClient(run_job=run_job))

        self.assertEqual(record["status"], "error")
        self.assertEqual(record["job_id"], "job_abc123")
        self.assertEqual(record["location"], "asia-northeast3")
        self.assertIn("error", response)
        self._assert_no_job_keys_in_response(response)

    async def test_dry_run_audit_has_no_job_id(self):
        response, record = await self._call_tool(_FakeClient(), dry_run=True)

        self.assertEqual(record["action"], "dry_run")
        self.assertNotIn("job_id", record)
        self.assertNotIn("location", record)
        self._assert_no_job_keys_in_response(response)


if __name__ == "__main__":
    unittest.main()
