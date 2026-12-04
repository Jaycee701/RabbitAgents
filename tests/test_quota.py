"""成本配额：token 记账、项目聚合、预算熔断。"""
from __future__ import annotations

import unittest

from backend import db, quota


class QuotaTestBase(unittest.TestCase):
    def setUp(self):
        db.init_db()
        db.reset_all()
        db.set_setting("quota.project_token_budget", "0")

    def tearDown(self):
        db.set_setting("quota.project_token_budget", "0")


class TestRecord(QuotaTestBase):
    def test_cost_computed_from_prices(self):
        cost = quota.record("pj_1", "plan", "m", 1_000_000, 0, price_in_per_mtok=0.14)
        self.assertAlmostEqual(cost, 0.14, places=6)

    def test_output_priced_separately(self):
        cost = quota.record("pj_1", "plan", "m", 0, 1_000_000, price_out_per_mtok=0.28)
        self.assertAlmostEqual(cost, 0.28, places=6)

    def test_zero_prices_give_zero_cost(self):
        self.assertEqual(quota.record("pj_1", "plan", "m", 5000, 5000), 0.0)

    def test_negative_tokens_clamped(self):
        cost = quota.record("pj_1", "plan", "m", -100, -100, 1.0, 1.0)
        self.assertEqual(cost, 0.0)

    def test_row_persisted(self):
        quota.record("pj_1", "plan", "deepseek-chat", 120, 80)
        row = db.q1("SELECT * FROM llm_usage WHERE project_id='pj_1'")
        self.assertEqual(row["prompt_tokens"], 120)
        self.assertEqual(row["completion_tokens"], 80)
        self.assertEqual(row["purpose"], "plan")


class TestAggregation(QuotaTestBase):
    def test_project_tokens_sums_both_directions(self):
        quota.record("pj_1", "plan", "m", 100, 50)
        quota.record("pj_1", "report", "m", 200, 60)
        self.assertEqual(quota.project_tokens("pj_1"), 410)

    def test_projects_are_isolated(self):
        quota.record("pj_1", "plan", "m", 100, 50)
        quota.record("pj_2", "plan", "m", 10, 5)
        self.assertEqual(quota.project_tokens("pj_1"), 150)
        self.assertEqual(quota.project_tokens("pj_2"), 15)

    def test_null_project_usage_excluded_from_project_lookup(self):
        quota.record(None, "review", "m", 300, 300)
        self.assertEqual(quota.project_tokens("pj_1"), 0)

    def test_project_cost_aggregates(self):
        quota.record("pj_1", "plan", "m", 1_000_000, 0, price_in_per_mtok=0.5)
        quota.record("pj_1", "plan", "m", 1_000_000, 0, price_in_per_mtok=0.5)
        self.assertAlmostEqual(quota.project_cost("pj_1"), 1.0, places=6)


class TestBudget(QuotaTestBase):
    def test_no_budget_never_exhausts(self):
        quota.record("pj_1", "plan", "m", 999_999, 0)
        gate = quota.check("pj_1")
        self.assertEqual(gate["budget"], 0)
        self.assertFalse(gate["exhausted"])
        self.assertEqual(gate["remaining"], -1)

    def test_under_budget_reports_remaining(self):
        db.set_setting("quota.project_token_budget", "1000")
        quota.record("pj_1", "plan", "m", 300, 200)
        gate = quota.check("pj_1")
        self.assertEqual(gate["spent"], 500)
        self.assertEqual(gate["remaining"], 500)
        self.assertFalse(gate["exhausted"])

    def test_exhausted_at_budget(self):
        db.set_setting("quota.project_token_budget", "100")
        quota.record("pj_1", "plan", "m", 60, 40)
        self.assertTrue(quota.check("pj_1")["exhausted"])

    def test_exhausted_over_budget(self):
        db.set_setting("quota.project_token_budget", "100")
        quota.record("pj_1", "plan", "m", 500, 500)
        gate = quota.check("pj_1")
        self.assertTrue(gate["exhausted"])
        self.assertEqual(gate["remaining"], -900)


class TestSummary(QuotaTestBase):
    def test_empty_summary(self):
        got = quota.summary()
        self.assertEqual(got["calls"], 0)
        self.assertEqual(got["cost_usd"], 0.0)
        self.assertEqual(got["by_purpose"], [])

    def test_grouped_by_purpose(self):
        # total_tokens 与 prompt+completion 同义（无缓存口径时），by_purpose 现在按它汇总。
        quota.record("pj_1", "plan", "m", 100, 0, total_tokens=100)
        quota.record("pj_1", "plan", "m", 100, 0, total_tokens=100)
        quota.record("pj_1", "report-polish", "m", 50, 0, total_tokens=50)
        got = quota.summary()
        self.assertEqual(got["calls"], 3)
        self.assertEqual(got["prompt_tokens"], 250)
        self.assertEqual(got["total_tokens"], 250)
        purposes = {row["purpose"]: row for row in got["by_purpose"]}
        self.assertEqual(purposes["plan"]["calls"], 2)
        self.assertEqual(purposes["plan"]["tokens"], 200)
        # 用量大的排前面
        self.assertEqual(got["by_purpose"][0]["purpose"], "plan")


if __name__ == "__main__":
    unittest.main()
