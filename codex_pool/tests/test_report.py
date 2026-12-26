import datetime as dt
import unittest
import unicodedata
from decimal import Decimal

from codex_pool.report import budget_report, render_report


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 1, 8, 12).timestamp()
        self.row = {"model": "sample", "started": self.now - 2 * 86400, "outcome": "response.completed",
                    "input_tokens": 1000, "cached_tokens": 800, "output_tokens": 100,
                    "cache_write_tokens": 0, "actual_cost": None}
        self.sample = {"id": 1, "model": "sample", "currency": "CNY", "status": "accepted",
                       "start": self.now - 86400, "end": self.now, "requests": 2,
                       "input_tokens": 1000, "cached_tokens": 800, "output_tokens": 100, "amount": "1.1"}

    def report(self, rows=None, samples=None, prices=None, period="week"):
        return budget_report(rows if rows is not None else [self.row], samples or [], prices or {},
                             "CNY", self.now, period)

    def test_unknown_cost_is_not_zero(self):
        result = self.report()
        self.assertIsNone(result["models"][0]["actual_cost"])
        self.assertIsNone(result["models"][0]["estimated_cost"])
        self.assertIsNone(result["comparisons"][0]["monthly_cost"])

    def test_configured_rates_do_not_double_count_cached_tokens(self):
        result = self.report(prices={"sample": {"input": "10", "cached_input": "1", "output": "20"}})
        self.assertEqual(Decimal(result["models"][0]["estimated_cost"]), Decimal("0.0048"))
        self.assertEqual(result["workload"]["input_tokens"], 1000)

    def test_calibration_is_weighted_by_tokens_and_forecast_uses_observed_days(self):
        second = dict(self.sample, id=2, input_tokens=3000, output_tokens=300, amount="6.6")
        result = self.report(samples=[self.sample, second])
        info = result["models"][0]["pricing"]
        self.assertEqual(Decimal(info["blended_per_million"]), Decimal("1750"))
        self.assertEqual(info["sample_ids"], [1, 2])
        comparison = result["comparisons"][0]
        self.assertEqual(Decimal(comparison["observed_workload_cost"]), Decimal("1.925"))
        self.assertEqual(Decimal(comparison["weekly_cost"]), Decimal("6.7375"))
        self.assertEqual(Decimal(comparison["monthly_cost"]), Decimal("29.8375"))
        self.assertIsNone(result["models"][0]["actual_cost"])

    def test_failed_stale_and_wrong_currency_samples_are_excluded(self):
        for sample in (dict(self.sample, status="mixed_models"), dict(self.sample, currency="USD"),
                       dict(self.sample, end=self.now - 31 * 86400)):
            self.assertIsNone(self.report(samples=[sample])["models"][0]["estimated_cost"])

    def test_partial_coverage_and_provisional_forecast(self):
        valid = dict(self.row, started=self.now - 3600)
        missing = dict(valid, input_tokens=None, output_tokens=None, cached_tokens=None)
        result = self.report(rows=[valid, missing], samples=[self.sample])
        self.assertEqual(result["workload"]["excluded_requests"], 1)
        self.assertEqual(result["models"][0]["estimated_known_requests"], 1)
        self.assertEqual(Decimal(result["comparisons"][0]["weekly_cost"]), Decimal("184.8"))
        self.assertTrue(result["provisional"])
        self.assertEqual(result["workload"]["cache_hit_rate"], 0.8)
        self.assertIn("临时预测", render_report({"budget": result, "calibration_samples": []}))
        zero = self.report(rows=[dict(valid, started=self.now, input_tokens=0, cached_tokens=0)], samples=[self.sample])
        self.assertIsNone(zero["comparisons"][0]["weekly_cost"])
        self.assertIsNone(zero["models"][0]["cache_hit_rate"])

    def test_cache_rate_is_weighted_by_input(self):
        result = self.report(rows=[self.row, dict(self.row, input_tokens=3000, cached_tokens=0)])
        self.assertEqual(result["models"][0]["cache_hit_rate"], 0.2)
        self.assertIn("20.00%", render_report({"budget": result, "calibration_samples": []}))

    def test_month_and_week_filter_calendar_boundaries(self):
        old = dict(self.row, started=dt.datetime(2026, 1, 2).timestamp())
        self.assertEqual(self.report(rows=[old])["workload"]["requests"], 0)
        self.assertEqual(self.report(rows=[old], period="month")["workload"]["requests"], 1)

    def test_unseen_model_can_be_compared_using_configured_prices(self):
        result = self.report(prices={"alternative": {"input": "1", "cached_input": "0.5", "output": "2"}})
        comparison = next(r for r in result["comparisons"] if r["model"] == "alternative")
        self.assertEqual(Decimal(comparison["observed_workload_cost"]), Decimal("0.0008"))
        output = render_report({"budget": result, "calibration_samples": []})
        self.assertIn("CNY", output)
        self.assertIn("—", output)
        self.assertIn("alternative", output)

    def test_cache_writes_are_counted_once_in_empirical_estimates(self):
        row = dict(self.row, cache_write_tokens=100)
        sample = dict(self.sample, cache_write_tokens=100)
        result = self.report(rows=[row], samples=[sample])
        self.assertEqual(result["workload"]["priceable_requests"], 1)
        self.assertEqual(result["models"][0]["cache_write_tokens"], 100)
        self.assertEqual(Decimal(result["models"][0]["estimated_cost"]), Decimal("1.1"))
        result = self.report(rows=[row], prices={"sample": {"input": "1", "cached_input": "1", "output": "1"}})
        self.assertIsNone(result["models"][0]["estimated_cost"])

    def test_tables_align_unicode_and_summarize_missing_prices(self):
        row = dict(self.row, model="测试模型-with-a-very-long-name\n\033[31m")
        output = render_report({"budget": self.report(rows=[row]), "calibration_samples": []})
        widths = []
        for line in output.splitlines():
            if line.startswith("┌"):
                widths = []
            if line.startswith(("┌", "│", "├", "└")):
                widths.append(sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in line))
            if line.startswith("└"):
                self.assertEqual(len(set(widths)), 1)
        self.assertNotIn("\033", output)
        self.assertIn("暂不能估算", output)
        self.assertNotIn("unknown", output)
        self.assertIn("合计", output)

    def test_table_marks_partial_cost_and_keeps_sample_rate(self):
        rows = [dict(self.row, actual_cost="0.2"), dict(self.row, input_tokens=None, output_tokens=None)]
        result = self.report(rows=rows, samples=[self.sample])
        output = render_report({"budget": result, "calibration_samples": []})
        self.assertIn("0.2000*", output)
        self.assertIn("1.1000*", output)
        self.assertIn("1,000.0000", output)
        self.assertIn("1窗/2请求", output)
        self.assertIn("1 条请求用量不完整", output)
        self.assertNotIn("sample tokens", output)

    def test_summary_only_counts_successful_requests(self):
        rows = [dict(self.row, effort="medium"),
                dict(self.row, outcome="response.failed", effort="high", actual_cost="1"),
                dict(self.row, outcome="interrupted", model="other"),
                dict(self.row, outcome="in_flight", model="pending")]
        result = self.report(rows=rows, samples=[self.sample])
        self.assertEqual(len(result["models"]), 1)
        model = result["models"][0]
        self.assertEqual(model["efforts"], {"medium": 1})
        self.assertEqual(model["requests"], 1)
        self.assertIsNone(model["actual_cost"])
        self.assertEqual(result["workload"]["input_tokens"], 1000)
        self.assertEqual(result["workload"]["failed_requests"], 2)
        self.assertEqual(result["workload"]["in_flight"], 1)
        output = render_report({"budget": result, "calibration_samples": []})
        self.assertIn("总 token", output)
        self.assertNotIn("本期折算", output)
        self.assertIn("异常 2", output)
        self.assertNotIn("用量不完整", output)

    def test_report_distinguishes_failure_origins_without_changing_coverage(self):
        rows = [dict(self.row, outcome=outcome, input_tokens=None, output_tokens=None)
                for outcome in ("interrupted", "upstream_timeout", "client_disconnected", "upstream_rejected_403")]
        result = self.report(rows=rows)
        self.assertEqual(result["workload"]["excluded_requests"], 4)
        self.assertEqual(result["failure_reasons"]["upstream_timeout"], 1)
        output = render_report({"budget": result, "calibration_samples": []})
        for text in ("未完成请求分类", "历史中断", "上游超时", "客户端连接断开", "上游 HTTP 403"):
            self.assertIn(text, output)


if __name__ == "__main__":
    unittest.main()
