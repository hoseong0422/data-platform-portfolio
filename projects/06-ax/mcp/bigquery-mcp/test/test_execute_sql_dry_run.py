"""execute_sql(dry_run=True) 사전 검사 경로 테스트.

dry-run은 "실행 없이 검증만" 이라는 계약이 핵심이므로, 검증 결과 필드뿐 아니라
**실제 쿼리 job이 생성되지 않는지**(client.query 호출 횟수)까지 확인한다.
"""

import unittest
from unittest.mock import patch

from google.cloud import bigquery

import access_policy
from bigquery_client import BigQueryClient, _human_bytes
from config import settings

_QUERY = "SELECT event_date FROM `analytics-project.analytics.metrics_dau_mau`"
_CATALOG_QUERY = "SELECT * FROM `analytics-project.data_catalog.assets`"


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


class _FakeJob:
    def __init__(self, statement_type="SELECT", total_bytes_processed=0, referenced_tables=(), schema=()):
        self.statement_type = statement_type
        self.total_bytes_processed = total_bytes_processed
        self.referenced_tables = list(referenced_tables)
        self.schema = list(schema)

    def result(self, max_results=None):  # 실제 실행 경로에서만 호출됨
        raise AssertionError("dry_run 경로에서 job.result()가 호출되면 안 된다")


class _FakeClient:
    """client.query() 호출을 기록하는 최소 스텁."""

    def __init__(self, dry_job, run_job=None):
        self._dry_job = dry_job
        self._run_job = run_job
        self.calls = []

    def query(self, query, job_config=None, location=None):
        self.calls.append({"query": query, "dry_run": bool(getattr(job_config, "dry_run", False))})
        if getattr(job_config, "dry_run", False):
            return self._dry_job
        if self._run_job is None:
            raise AssertionError("실제 실행 job이 준비되지 않았는데 실행 경로가 호출됨")
        return self._run_job

    @property
    def dry_run_call_count(self):
        return sum(1 for c in self.calls if c["dry_run"])

    @property
    def real_run_call_count(self):
        return sum(1 for c in self.calls if not c["dry_run"])


def _dry_job(**kwargs):
    kwargs.setdefault("total_bytes_processed", 1_234_567_890)
    kwargs.setdefault("referenced_tables", [_FakeTableRef("analytics-project", "analytics", "metrics_dau_mau")])
    kwargs.setdefault("schema", [_FakeField("event_date", "DATE")])
    return _FakeJob(**kwargs)


class ExecuteSqlDryRunTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 프로젝트 allowlist는 fail-closed이므로 테스트마다 명시적으로 세팅한다.
        self._patches = [
            patch.object(settings, "allowed_project_ids", "analytics-project"),
            patch.object(settings, "allowed_dataset_ids", ""),
            patch.object(settings, "disallowed_dataset_ids", ""),
            patch.object(settings, "query_max_bytes_billed", 0),
            patch.object(settings, "query_price_per_tib_usd", 6.25),
            patch.object(settings, "default_location", ""),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patches])

    async def _run(self, query=_QUERY, dry_run=True, client=None):
        client = client or _FakeClient(_dry_job())
        with patch.object(BigQueryClient, "_client", return_value=client):
            result = await BigQueryClient.execute_sql(None, query, "analytics-project", 1000, dry_run=dry_run)
        return result, client

    async def test_dry_run_returns_estimate_without_executing(self):
        result, client = await self._run()

        self.assertNotIn("error", result)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["statement_type"], "SELECT")
        self.assertEqual(result["total_bytes_processed"], 1_234_567_890)
        self.assertEqual(result["total_bytes_human"], "1.15 GiB")
        self.assertEqual(result["referenced_tables"], ["analytics-project.analytics.metrics_dau_mau"])
        self.assertEqual(result["schema"], [{"name": "event_date", "type": "DATE", "mode": "NULLABLE"}])
        # 결과 행은 반환하지 않는다 (데이터를 읽지 않았으므로)
        self.assertNotIn("rows", result)
        # dry-run 1회만, 실제 실행 0회
        self.assertEqual(client.dry_run_call_count, 1)
        self.assertEqual(client.real_run_call_count, 0)

    async def test_dry_run_reports_estimated_cost(self):
        result, _ = await self._run()

        # 1,234,567,890 bytes / 2^40 * 6.25 USD = 0.0070176...
        self.assertAlmostEqual(result["estimated_cost_usd"], 0.007018, places=6)
        self.assertIn("6.25/TiB", result["cost_note"])

    async def test_cost_omitted_when_price_not_configured(self):
        with patch.object(settings, "query_price_per_tib_usd", 0):
            result, _ = await self._run()

        self.assertNotIn("estimated_cost_usd", result)
        self.assertNotIn("cost_note", result)
        # 단가를 안 넣어도 스캔량은 그대로 제공된다
        self.assertEqual(result["total_bytes_processed"], 1_234_567_890)

    async def test_dry_run_rejects_non_select(self):
        client = _FakeClient(_dry_job(statement_type="INSERT"))
        result, client = await self._run(client=client)

        self.assertIn("error", result)
        self.assertEqual(result["_status"], "denied")
        self.assertIn("SELECT 쿼리만 실행 가능", result["error"])
        self.assertEqual(client.real_run_call_count, 0)

    async def test_dry_run_rejects_disallowed_dataset(self):
        client = _FakeClient(
            _dry_job(referenced_tables=[_FakeTableRef("analytics-project", "data_catalog", "assets")])
        )
        with patch.object(settings, "disallowed_dataset_ids", "analytics-project.data_catalog"):
            result, client = await self._run(query=_CATALOG_QUERY, client=client)

        self.assertIn("error", result)
        self.assertEqual(result["_status"], "denied")
        self.assertIn("차단 목록", result["error"])

    async def test_dry_run_rejects_project_outside_allowlist(self):
        client = _FakeClient(_dry_job())
        with patch.object(BigQueryClient, "_client", return_value=client):
            result = await BigQueryClient.execute_sql(None, _QUERY, "other-project", 1000, dry_run=True)

        self.assertIn("error", result)
        self.assertEqual(result["_status"], "denied")
        # allowlist 검사는 API 호출 전에 끝나므로 dry-run조차 나가지 않는다
        self.assertEqual(client.dry_run_call_count, 0)

    async def test_dry_run_flags_cap_exceeded_instead_of_denying(self):
        # dry-run은 과금되지 않으므로, 한도 초과는 거부가 아니라 "실행하면 막힌다"는 정보로 준다.
        with patch.object(settings, "query_max_bytes_billed", 1_000_000):
            result, _ = await self._run()

        self.assertNotIn("error", result)
        self.assertEqual(result["max_bytes_billed"], 1_000_000)
        self.assertTrue(result["exceeds_max_bytes_billed"])

    async def test_dry_run_reports_cap_not_exceeded(self):
        with patch.object(settings, "query_max_bytes_billed", 10_000_000_000):
            result, _ = await self._run()

        self.assertFalse(result["exceeds_max_bytes_billed"])

    async def test_cap_keys_absent_when_no_cap_configured(self):
        result, _ = await self._run()

        self.assertNotIn("max_bytes_billed", result)
        self.assertNotIn("exceeds_max_bytes_billed", result)

    async def test_real_execution_still_denies_when_cap_exceeded(self):
        # dry-run의 완화된 처리가 실제 실행 경로의 한도 강제를 약화시키지 않아야 한다.
        client = _FakeClient(_dry_job())
        with patch.object(settings, "query_max_bytes_billed", 1_000_000):
            with patch.object(BigQueryClient, "_client", return_value=client):
                result = await BigQueryClient.execute_sql(None, _QUERY, "analytics-project", 1000, dry_run=False)

        self.assertIn("error", result)
        self.assertEqual(result["_status"], "denied")
        self.assertIn("한도", result["error"])
        self.assertEqual(client.real_run_call_count, 0)

    async def test_unparsable_query_still_validates_all_referenced_tables(self):
        # SQL 파싱 실패 시 fail-closed — 뷰 확장 예외를 적용하지 않고 전체를 엄격 검증한다.
        client = _FakeClient(
            _dry_job(referenced_tables=[_FakeTableRef("other-project", "somewhere", "t")])
        )
        with patch.object(access_policy, "extract_direct_dataset_refs", return_value=None):
            result, _ = await self._run(client=client)

        self.assertIn("error", result)
        self.assertEqual(result["_status"], "denied")


class HumanBytesTest(unittest.TestCase):
    def test_units(self):
        self.assertEqual(_human_bytes(0), "0 B")
        self.assertEqual(_human_bytes(512), "512 B")
        self.assertEqual(_human_bytes(2048), "2.00 KiB")
        self.assertEqual(_human_bytes(5 * 1024 ** 2), "5.00 MiB")
        self.assertEqual(_human_bytes(3 * 1024 ** 3), "3.00 GiB")
        self.assertEqual(_human_bytes(2 * 1024 ** 4), "2.00 TiB")
        # TiB 초과도 TiB로 표기 (PiB 단위까지 갈 쿼리는 상정하지 않음)
        self.assertEqual(_human_bytes(3072 * 1024 ** 4), "3072.00 TiB")


if __name__ == "__main__":
    unittest.main()
