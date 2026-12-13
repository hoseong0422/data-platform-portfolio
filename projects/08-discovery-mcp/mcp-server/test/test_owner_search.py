import unittest

from dashboards.pages._helpers import owner_basis_label, owners_text
from discovery.search import build_search_sql, owner_label_for_query, owner_label_from_email


def _params(params):
    return {p.name: getattr(p, "value", getattr(p, "values", None)) for p in params}


class OwnerLabelTests(unittest.TestCase):
    # airflow-dags Z018 merge_owner_history.sql 변환식과 같은 결과여야 한다.
    def test_dot_and_case(self) -> None:
        self.assertEqual(owner_label_from_email("Hong.GilDong@example.com"), "hong_gildong")

    def test_plus_becomes_underscore(self) -> None:
        self.assertEqual(owner_label_from_email("hong+test@example.com"), "hong_test")

    def test_hyphen_kept(self) -> None:
        self.assertEqual(
            owner_label_from_email("airflow-sa@proj.iam.gserviceaccount.com"), "airflow-sa"
        )

    def test_truncated_to_63(self) -> None:
        label = owner_label_from_email("a" * 70 + "@example.com")
        self.assertEqual(len(label), 63)

    def test_query_must_be_single_email(self) -> None:
        self.assertEqual(owner_label_for_query("  hong.gildong@example.com "), "hong_gildong")
        self.assertIsNone(owner_label_for_query("hong.gildong@example.com orders"))
        self.assertIsNone(owner_label_for_query("hong_gildong"))
        self.assertIsNone(owner_label_for_query("users"))
        self.assertIsNone(owner_label_for_query(""))


class BuildSearchSqlTests(unittest.TestCase):
    def test_plain_query_unchanged(self) -> None:
        sql, params = build_search_sql("users", None, 20)
        self.assertIn("WHERE SEARCH(", sql)
        self.assertNotIn("@owner", sql)
        self.assertIn("ORDER BY last_modified_at DESC NULLS LAST", sql)
        self.assertEqual(_params(params), {"query": "users", "limit": 20})

    def test_email_query_owner_first_with_original_search(self) -> None:
        sql, params = build_search_sql("hong.gildong@example.com", ["bq_table"], 5)
        self.assertIn("(@owner IN UNNEST(owners) OR SEARCH(", sql)
        self.assertIn("ORDER BY (@owner IN UNNEST(owners)) DESC", sql)
        self.assertIn("asset_type IN UNNEST(@asset_types)", sql)
        p = _params(params)
        self.assertEqual(p["owner"], "hong_gildong")
        self.assertEqual(p["query"], "hong.gildong@example.com")  # 원래 검색어 그대로

    def test_hyphen_email_skips_search(self) -> None:
        sql, params = build_search_sql("airflow-sa@proj.iam.gserviceaccount.com", None, 20)
        self.assertNotIn("SEARCH(", sql)
        self.assertIn("WHERE @owner IN UNNEST(owners)", sql)
        self.assertNotIn("query", _params(params))


class OwnerDisplayTests(unittest.TestCase):
    def test_known_basis_and_source(self) -> None:
        self.assertEqual(owner_basis_label("table_creator", "jobs"), "최초 생성자(작업 이력)")
        self.assertEqual(
            owner_basis_label("latest_shard_creator", "audit_log"), "최신 샤드 생성자(감사 로그 보정)"
        )

    def test_unknown_values_shown_as_is(self) -> None:
        self.assertEqual(owner_basis_label("team", "manual"), "team(manual)")
        self.assertEqual(owner_basis_label("table_creator", None), "최초 생성자")
        self.assertEqual(owner_basis_label(None, "jobs"), "")

    def test_owners_text_not_truncated(self) -> None:
        long_owner = "a" * 63
        self.assertEqual(
            owners_text([long_owner], "table_creator", "jobs"),
            f"{long_owner} · 기준: 최초 생성자(작업 이력)",
        )
        self.assertEqual(owners_text([], "table_creator", "jobs"), "-")
        self.assertEqual(owners_text(["hong_gildong"]), "hong_gildong")


if __name__ == "__main__":
    unittest.main()
