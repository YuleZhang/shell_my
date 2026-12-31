import datetime as dt
import unittest
import unicodedata
from decimal import Decimal

from codex_pool.report import budget_report, render_monthly_actual, render_report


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

    def ledger(self, **changes):
        value = {"month": "2026-01", "currency": "CNY", "as_of": self.now,
                 "confirmed_total": "12.5", "expected_accounts": 2, "known_accounts": 2,
                 "missing_accounts": [], "stale_accounts": [], "unsettled_accounts": [],
                 "complete": True, "finalized": False,
                 "accounts": [{"account": "alpha", "used": "7.5", "checked": self.now,
                               "finalized": False, "quota_error": False, "periods": ["2026-01"]},
                              {"account": "beta", "used": "5", "checked": self.now,
                               "finalized": False, "quota_error": False, "periods": ["2026-01"]}],
                 "scope": "all configured accounts; upstream cumulative quota used"}
        value.update(changes)
        return value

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

    def test_report_hides_failure_details_without_changing_coverage(self):
        rows = [dict(self.row, outcome=outcome, input_tokens=None, output_tokens=None)
                for outcome in ("interrupted", "upstream_timeout", "client_disconnected", "upstream_rejected_403")]
        result = self.report(rows=rows)
        self.assertEqual(result["workload"]["excluded_requests"], 4)
        self.assertEqual(result["failure_reasons"]["upstream_timeout"], 1)
        output = render_report({"budget": result, "calibration_samples": []})
        for text in ("未完成请求分类", "历史中断", "上游超时", "客户端连接断开", "上游 HTTP 403"):
            self.assertNotIn(text, output)
        self.assertIn("异常 4", output)

    def test_month_only_report_contains_real_account_wide_facts_without_budget(self):
        output = render_report({"monthly_actual": self.ledger()})
        self.assertIn("全账户真实消费（2026-01 · CNY）", output)
        self.assertNotIn("范围：", output)
        self.assertIn("12.5000 CNY", output)
        self.assertNotIn("alpha", output)
        self.assertNotIn("账户明细", output)
        self.assertIn("当前月未最终结算", output)
        self.assertIn("已观察部分合计", output)
        self.assertNotIn("月度已结算总额", output)
        self.assertNotIn("预算", output)
        self.assertNotIn("预计每月", output)

    def test_monthly_unknown_and_incomplete_coverage_never_become_zero_or_total(self):
        ledger = self.ledger(confirmed_total=None, expected_accounts=3, known_accounts=1,
                             missing_accounts=["missing"], complete=False,
                             stale_accounts=["alpha"], unsettled_accounts=["alpha"],
                             accounts=[{"account": "alpha", "used": None, "checked": None,
                                        "finalized": False, "quota_error": True, "periods": []}])
        output = render_monthly_actual(ledger)
        self.assertIn("已观察部分合计：— CNY（未知，不是 0）", output)
        self.assertIn("1/3", output)
        self.assertIn("覆盖不完整", output)
        self.assertIn("含过期快照", output)
        self.assertIn("等待上游结算", output)
        self.assertNotIn("missing", output)
        self.assertIn("额度查询失败 1", output)
        self.assertNotIn("月度已结算总额", output)
        self.assertNotIn("0.0000", output)

    def test_finalized_complete_month_has_a_real_total_and_old_pending_is_distinct(self):
        settled = self.ledger(finalized=True, unsettled_accounts=[],
                              accounts=[dict(account, finalized=True) for account in self.ledger()["accounts"]])
        output = render_monthly_actual(settled)
        self.assertIn("月度已结算总额：12.5000 CNY", output)
        self.assertIn("状态：已最终结算", output)
        pending = self.ledger(month="2025-12", finalized=False, unsettled_accounts=["beta"])
        self.assertIn("历史月待结算", render_monthly_actual(pending))
        failed = self.ledger(finalized=True, accounts=[dict(self.ledger()["accounts"][0], quota_error=True)])
        self.assertNotIn("月度已结算总额", render_monthly_actual(failed))

    def test_report_merges_calibration_and_monthly_total_without_double_counting(self):
        for samples in ([], [self.sample]):
            with self.subTest(samples=bool(samples)):
                output = render_report({"budget": self.report(samples=samples),
                                        "calibration_samples": samples, "monthly_actual": self.ledger()})
                self.assertIn("1. 当前期间 Token 实况、费用估算与预测", output)
                self.assertIn("费用估算与预测", output)
                self.assertIn("不是账户真实月度消费", output)
                self.assertEqual(output.count("2. 余额校准与真实消费"), 1)
                self.assertEqual(output.count("12.5000 CNY"), 1)
                self.assertGreater(output.index("2. 余额校准与真实消费"), output.index("费用估算与预测"))
                for removed in ("未完成请求分类", "1.4 事实与估算", "账户明细", "账户月度真实上游额度消费",
                                "请求实扣仅来自响应明示金额", "alpha", "beta"):
                    self.assertNotIn(removed, output)
                if samples:
                    self.assertIn("校准样本（近 30 天", output)
                    self.assertIn("消费增量", output)
                    self.assertNotIn("13.6000", output)


if __name__ == "__main__":
    unittest.main()
