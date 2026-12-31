import datetime as dt
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from codex_pool.config import PoolError
from codex_pool.state import MIN_BINDING_SECONDS, Pool, query_quota, week_boundary
from support import fixture


class StateTests(unittest.TestCase):
    def setUp(self):
        sleeper = patch("codex_pool.state.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.temp, self.config, self.balances = fixture()
        self.addCleanup(self.temp.cleanup)
        self.now = dt.datetime(2026, 1, 5, 9).timestamp()
        self.calls = []

        def query(account):
            self.calls.append(account)
            value = self.balances[account]
            if isinstance(value, Exception):
                raise value
            return value.copy()

        self.query = query
        self.pool = Pool(self.config, query, lambda: self.now)
        self.addCleanup(lambda: self.pool.close())

    def test_balances_new_families_and_keeps_existing_for_longer_than_twelve_hours(self):
        self.assertEqual(self.pool.choose("one"), "alpha")
        self.assertEqual(self.pool.choose("two"), "beta")
        self.now += MIN_BINDING_SECONDS * 2
        self.assertEqual(self.pool.choose("one"), "alpha")
        self.assertEqual(len(self.calls), 6)

    def test_resume_and_related_session_survive_restart(self):
        family = self.pool.family("root-session", explicit="task")
        account = self.pool.choose(family)
        self.assertEqual(self.pool.family("child-session", parent="root-session"), family)
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.assertEqual(self.pool.family("root-session"), family)
        self.assertEqual(self.pool.family("child-session"), family)
        self.assertEqual(self.pool.choose(family), account)
        self.assertEqual(len(self.calls), 3)
        with self.assertRaises(PoolError):
            self.pool.family("root-session", "different")

    def test_zero_is_early_switch_exception_and_only_outgoing_account_is_queried(self):
        self.pool.choose("one")
        self.calls.clear()
        self.now += 60
        self.balances["alpha"].update(used="100", remaining="0")
        self.pool.exhausted("alpha")
        self.assertEqual(self.pool.choose("one"), "beta")
        self.assertEqual(self.calls, ["alpha"])
        self.assertEqual(self.pool.status()["recent_switches"][0]["reason"], "zero_balance")

    def test_reserve_only_after_all_normals_exhausted(self):
        self.balances["alpha"].update(used="100", remaining="0")
        self.assertEqual(self.pool.choose("first"), "beta")
        self.pool.exhausted("beta")
        self.balances["beta"].update(used="100", remaining="0")
        self.assertEqual(self.pool.choose("first"), "reserve")

    def test_cached_exhaustion_switches_each_family_without_rejected_requests(self):
        self.pool.choose("one")
        self.pool.family("child", parent="one")
        with self.pool.db:
            self.pool.db.execute("INSERT INTO bindings VALUES (?,?,?,?)", ("two", "alpha", self.now, self.now))
        self.balances["alpha"].update(used="100", remaining="0")
        self.pool.refresh_one("alpha", "weekly")
        self.now += 60
        self.assertEqual(self.pool.choose("one"), "beta")
        self.assertEqual(self.pool.choose("two"), "beta")
        self.assertEqual(self.pool.choose(self.pool.family("child")), "beta")
        self.assertEqual(len(self.pool.report()["switches"]), 2)
        self.assertEqual(self.pool.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)

    def test_attempted_account_is_not_reused_after_balance_recovers(self):
        self.pool.choose("one")
        self.calls.clear()
        self.assertEqual(self.pool.choose("one", {"alpha"}), "beta")
        self.assertEqual(self.calls, [])
        with self.assertRaises(PoolError):
            self.pool.choose("one", {"alpha", "beta"})

    def test_unknown_normal_blocks_reserve_and_failed_sweep_does_not_repeat(self):
        self.balances["alpha"] = PoolError("synthetic failure")
        self.balances["beta"].update(used="100", remaining="0")
        with self.assertRaises(PoolError):
            self.pool.choose("one")
        with self.assertRaises(PoolError):
            self.pool.choose("one")
        self.pool.status()
        self.assertEqual(self.calls.count("alpha"), 21)
        self.assertEqual(len(self.calls), 23)
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.assertFalse(self.pool.refresh_due())
        self.assertEqual(len(self.calls), 23)
        alpha = next(a for a in self.pool.status()["accounts"] if a["id"] == "alpha")
        self.assertEqual(alpha["refresh_attempts"], 21)
        self.assertFalse(alpha["refresh_complete"])

    def test_refresh_retries_only_failed_accounts_until_success(self):
        def query(account):
            if account == "alpha" and self.calls.count(account) < 2:
                self.calls.append(account)
                raise PoolError("temporary failure")
            return self.query(account)

        self.pool.query = query
        self.assertTrue(self.pool.refresh_due())
        self.assertEqual(self.calls.count("alpha"), 3)
        self.assertEqual(self.calls.count("beta"), 1)
        self.assertEqual(self.calls.count("reserve"), 1)
        self.assertTrue(all(a["refresh_complete"] for a in self.pool.status()["accounts"]))
        self.assertFalse(self.pool.refresh_due())

    def test_manual_refresh_requeries_all_accounts_without_changing_schedule_or_bindings(self):
        self.pool.choose("one")
        before = self.pool.status()
        self.calls.clear()
        self.now += 60
        self.balances["beta"].update(used="25", remaining="75")
        self.assertTrue(self.pool.refresh_due(force=True))
        self.assertCountEqual(self.calls, self.balances)
        after = self.pool.status()
        self.assertEqual(after["refresh_schedule"], before["refresh_schedule"])
        self.assertEqual(after["bindings"], before["bindings"])
        self.assertTrue(all(a["refresh_complete"] and a["refresh_attempts"] == 1 for a in after["accounts"]))
        self.assertEqual(next(a for a in after["accounts"] if a["id"] == "beta")["used"], "25")
        self.assertEqual(self.pool.db.execute("SELECT COUNT(*) FROM snapshots WHERE reason='manual'").fetchone()[0], 3)
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.assertFalse(self.pool.refresh_due())
        self.assertEqual(len(self.calls), 3)

    def test_manual_refresh_resets_retry_budget_and_preserves_failed_snapshot(self):
        self.pool.refresh_due()
        self.balances["alpha"] = PoolError("synthetic failure")
        self.calls.clear()
        self.assertTrue(self.pool.refresh_due(force=True))
        self.assertEqual(self.calls.count("alpha"), 21)
        self.assertEqual(self.calls.count("beta"), 1)
        alpha = next(a for a in self.pool.status()["accounts"] if a["id"] == "alpha")
        self.assertEqual(alpha["remaining"], "90")
        self.assertTrue(alpha["quota_error"])
        self.assertFalse(alpha["refresh_complete"])
        self.assertFalse(self.pool.refresh_due())
        self.balances["alpha"] = self.balances["beta"].copy()
        self.calls.clear()
        self.assertTrue(self.pool.refresh_due(force=True))
        self.assertCountEqual(self.calls, self.balances)
        self.assertTrue(all(a["refresh_complete"] for a in self.pool.status()["accounts"]))

    def test_background_refresh_start_failure_can_resume(self):
        with patch("codex_pool.state.threading.Thread.start", side_effect=RuntimeError("cannot start")):
            with self.assertRaises(RuntimeError):
                self.pool.refresh_due(force=True, background=True)
        self.assertTrue(self.pool.refresh_done.is_set())
        self.assertTrue(self.pool.refresh_due())
        self.assertCountEqual(self.calls, self.balances)

    def test_restart_continues_interrupted_sweep_without_resetting_attempts(self):
        self.pool.refresh_due()
        with self.pool.db:
            self.pool.db.execute("UPDATE refresh_accounts SET attempts=20,complete=0 WHERE account='alpha'")
        self.pool.close()
        self.balances["alpha"] = PoolError("still failing")
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.calls.clear()
        self.assertTrue(self.pool.refresh_due())
        self.assertEqual(self.calls, ["alpha"])
        self.assertFalse(self.pool.refresh_due())
        self.now += 7 * 86400
        self.pool.refresh_due()
        self.assertEqual(self.calls.count("alpha"), 22)

    def test_upgrade_resumes_only_failed_accounts_in_existing_sweep(self):
        self.pool.refresh_due()
        with self.pool.db:
            self.pool.db.execute("DROP TABLE refresh_accounts")
            self.pool.db.execute("UPDATE accounts SET checked=NULL,remaining=NULL,quota_error=1 WHERE id='alpha'")
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.calls.clear()
        self.pool.refresh_due()
        self.assertEqual(self.calls, ["alpha"])
        alpha = next(a for a in self.pool.status()["accounts"] if a["id"] == "alpha")
        self.assertEqual(alpha["refresh_attempts"], 2)
        self.assertTrue(alpha["refresh_complete"])

    def test_weekly_boundary_and_first_use_after_missed_deadline(self):
        self.pool.choose("one")
        self.now = dt.datetime(2026, 1, 12, 7, 59).timestamp()
        self.assertTrue(self.pool.refresh_due())
        self.now = dt.datetime(2026, 1, 12, 8).timestamp()
        self.assertTrue(self.pool.refresh_due())
        self.assertFalse(self.pool.refresh_due())
        self.now = dt.datetime(2026, 1, 21, 12).timestamp()
        self.pool.choose("one")
        self.assertEqual(len(self.calls), 12)
        self.assertEqual(week_boundary(self.now), dt.datetime(2026, 1, 19, 8).timestamp())

    def test_query_failure_keeps_positive_snapshot_and_binding(self):
        self.pool.choose("one")
        self.balances["alpha"] = PoolError("synthetic failure")
        self.now += 7 * 86400
        self.assertEqual(self.pool.choose("one"), "alpha")
        account = next(a for a in self.pool.status()["accounts"] if a["id"] == "alpha")
        self.assertEqual(account["remaining"], "90")
        self.assertEqual(account["quota_error"], 1)

    def test_usage_actual_estimate_and_reconciliation_stay_separate(self):
        self.pool.choose("one")
        self.config.prices = {"test-model": {"input": "2", "cached_input": "1", "output": "4"}}
        ident = self.pool.begin("one", "alpha", "test-model", "/v1/responses")
        self.pool.finish(ident, "completed", {"usage": {"input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 20}, "output_tokens": 50,
            "output_tokens_details": {"reasoning_tokens": 30}, "charge": "0.01"}})
        self.pool.finish(ident, "completed", {"usage": {"charge": "900"}})
        self.now += 60
        self.balances["alpha"].update(used="12", remaining="88")
        self.pool.refresh_one("alpha", "switch")
        report = self.pool.report()
        row = report["by_day_account_model"][0]
        self.assertEqual(row["input_tokens"], 100)
        self.assertEqual(row["output_tokens"], 50)
        self.assertEqual(row["actual_cost"], "0.01")
        self.assertEqual(row["estimated_cost"], "0.00038")
        self.assertEqual(report["account_only_reconciliations"][0]["actual_delta"], "2")

    def test_missing_usage_is_unknown_and_reset_is_not_a_negative_charge(self):
        self.pool.choose("one")
        ident = self.pool.begin("one", "alpha", "test-model", "/v1/responses")
        self.pool.finish(ident, "interrupted")
        self.balances["alpha"].update(used="0", remaining="100", period_id="period-two")
        self.pool.refresh_one("alpha", "weekly")
        report = self.pool.report()
        self.assertEqual(report["by_day_account_model"][0]["unknown_actual_cost"], 1)
        self.assertEqual(report["by_day_account_model"][0]["unknown_usage"], 1)
        self.assertEqual(report["account_only_reconciliations"], [])

    def test_private_adapter_errors_do_not_echo_credentials(self):
        self.config.quota_command = ["not-a-real-adapter"]
        with patch("codex_pool.state.subprocess.run", side_effect=OSError(self.config.keys["alpha"])):
            with self.assertRaises(PoolError) as error:
                query_quota(self.config, "alpha")
        self.assertNotIn(self.config.keys["alpha"], str(error.exception))

    def test_concurrent_first_requests_share_one_sweep_and_spread_bindings(self):
        with ThreadPoolExecutor(max_workers=8) as workers:
            accounts = list(workers.map(self.pool.choose, ["family-%d" % i for i in range(20)]))
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(accounts.count("alpha"), 10)
        self.assertEqual(accounts.count("beta"), 10)

    def test_status_is_available_while_quota_adapter_is_waiting(self):
        entered, release = threading.Event(), threading.Event()

        def query(account):
            entered.set()
            release.wait(5)
            return self.balances[account].copy()

        self.pool.query = query
        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(self.pool.refresh_due)
            self.assertTrue(entered.wait(2))
            try:
                self.assertTrue(self.pool.status()["refresh_in_progress"])
            finally:
                release.set()
            self.assertTrue(future.result(timeout=2))

    def test_returned_model_and_cache_write_tokens_are_recorded(self):
        self.pool.choose("one")
        ident = self.pool.begin("one", "alpha", "alias-model", "/v1/responses")
        self.pool.finish(ident, "completed", {"model": "actual-model", "usage": {
            "input_tokens": 100, "input_tokens_details": {"cache_write_tokens": 60},
            "output_tokens": 20}})
        row = self.pool.db.execute("SELECT * FROM requests WHERE id=?", (ident,)).fetchone()
        self.assertEqual(row["requested_model"], "alias-model")
        self.assertEqual(row["model"], "actual-model")
        self.assertEqual(row["cache_write_tokens"], 60)
        self.assertIsNone(row["estimated_cost"])

    def test_child_before_parent_reserves_family_and_rejects_later_conflict(self):
        family = self.pool.family("child", parent="root")
        account = self.pool.choose(family)
        self.assertEqual(self.pool.family("root"), family)
        self.assertEqual(self.pool.choose(self.pool.family("fork", parent="root")), account)
        with self.assertRaises(PoolError):
            self.pool.family("root", explicit="different-family")
        self.assertEqual(len(self.pool.status()["bindings"]), 1)

    def test_group_only_requests_create_one_nonnull_alias(self):
        for _ in range(3):
            self.assertEqual(self.pool.family(None, explicit="group"), "group")
        self.assertEqual(self.pool.db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
        self.assertEqual(self.pool.db.execute("SELECT COUNT(*) FROM sessions WHERE session IS NULL").fetchone()[0], 0)

    def test_verified_exhaustion_survives_stale_positive_snapshot(self):
        self.pool.choose("one")
        self.pool.exhausted("alpha")
        self.assertEqual(self.pool.choose("one"), "beta")
        alpha = next(a for a in self.pool.status()["accounts"] if a["id"] == "alpha")
        self.assertEqual(alpha["remaining"], "90")
        self.assertEqual(alpha["exhausted"], 1)
        self.balances["alpha"]["period_id"] = "new-period"
        self.pool.refresh_one("alpha", "weekly")
        alpha = next(a for a in self.pool.status()["accounts"] if a["id"] == "alpha")
        self.assertEqual(alpha["exhausted"], 0)

    def test_signed_billing_corrections_reconcile_to_snapshots(self):
        self.pool.choose("one")
        for used, remaining in [("20", "80"), ("15", "85")]:
            self.balances["alpha"].update(used=used, remaining=remaining)
            self.pool.refresh_one("alpha", "switch")
        self.assertEqual([r["actual_delta"] for r in self.pool.report()["account_only_reconciliations"]], ["10", "-5"])

    def test_refresh_wait_scales_with_number_of_adapter_waves(self):
        self.pool.ids = {"account-%d" % i for i in range(40)}
        self.assertEqual(self.pool.refresh_wait_seconds(), 6710)

    def test_overdrawn_budget_is_exhausted_and_keeps_actual_used_amount(self):
        self.balances["alpha"].update(used="101.25", total="100", remaining="0")
        self.assertEqual(self.pool.choose("one"), "beta")
        alpha = next(a for a in self.pool.status()["accounts"] if a["id"] == "alpha")
        self.assertEqual(alpha["used"], "101.25")
        self.assertEqual(alpha["remaining"], "0")
        self.assertEqual(alpha["exhausted"], 1)
        self.assertEqual(alpha["quota_error"], 0)

    def start_calibration(self):
        self.config.calibration_exclusive = True
        self.pool.refresh_due()
        self.calls.clear()
        self.now += 1

    def calibrated_request(self, model="test-model", complete=True, written=0):
        ident = self.pool.begin("family", "alpha", model, "/v1/responses")
        if complete:
            self.pool.finish(ident, "response.completed", {"usage": {"input_tokens": 1000,
                "input_tokens_details": {"cached_tokens": 800, "cache_write_tokens": written}, "output_tokens": 100}})
        return ident

    def test_calibration_records_same_model_tokens_against_balance_delta(self):
        self.start_calibration()
        self.calibrated_request()
        self.balances["alpha"].update(used="11.1", remaining="88.9")
        self.now += 121
        self.pool.refresh_one("alpha", "switch")
        sample = self.pool.report()["calibration_samples"][0]
        self.assertEqual(sample["status"], "accepted")
        self.assertEqual(sample["amount"], "1.1")
        self.assertEqual(sample["input_tokens"], 1000)
        self.assertEqual(sample["cached_tokens"], 800)
        self.assertEqual(sample["output_tokens"], 100)
        self.assertEqual(self.calls, ["alpha"])
        self.pool.status()
        self.pool.report()
        self.pool.refresh_due()
        self.assertEqual(self.calls, ["alpha"])

    def test_calibration_does_not_assign_mixed_models_or_missing_usage(self):
        self.start_calibration()
        self.calibrated_request("one")
        self.calibrated_request("two")
        self.balances["alpha"].update(used="12", remaining="88")
        self.now += 121
        self.pool.refresh_one("alpha", "switch")
        self.assertEqual(self.pool.report()["calibration_samples"][0]["status"], "mixed_models")
        self.now += 1
        ident = self.calibrated_request(complete=False)
        self.pool.finish(ident, "interrupted")
        self.balances["alpha"].update(used="13", remaining="87")
        self.now += 121
        self.pool.refresh_one("alpha", "calibration")
        self.assertEqual(self.pool.report()["calibration_samples"][-1]["status"], "incomplete_usage")

    def test_anomaly_threshold_keeps_both_risk_levels_priceable(self):
        self.start_calibration()
        for count, outcome, risk in [(9, "upstream_rejected_503", "high"), (10, "interrupted", "low")]:
            for _ in range(count):
                self.calibrated_request()
            for status in ("upstream_rejected_402", "upstream_rejected_403", "upstream_rejected_502", outcome):
                self.pool.finish(self.calibrated_request("other", complete=False), status)
            self.now += 121
            self.balances["alpha"].update(used=str(count + 2), remaining=str(98 - count))
            self.pool.refresh_one("alpha", "switch")
            sample = self.pool.report()["calibration_samples"][-1]
            self.assertEqual(sample["status"], "accepted")
            self.assertEqual(sample["risk"], risk)
            self.assertEqual(sample["anomalies"], 1)
            self.assertEqual(sample["requests"], count + 1)
            self.assertEqual(sample["input_tokens"], count * 1000)
            self.now += 1

    def test_backfill_uses_prior_snapshot_once_without_new_queries(self):
        self.pool.refresh_due()
        self.now += 1
        self.calibrated_request()
        self.now += 121
        self.balances["alpha"].update(used="11", remaining="89")
        self.pool.refresh_one("alpha", "recovery")
        self.calls.clear()
        self.config.calibration_exclusive = True
        for _ in range(2):
            self.pool.close()
            self.pool = Pool(self.config, self.query, lambda: self.now)
            samples = self.pool.report()["calibration_samples"]
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0]["amount"], "1")
        self.assertFalse(self.calls)

    def test_backfill_skips_snapshot_inside_request(self):
        self.pool.refresh_due()
        self.now += 1
        self.calibrated_request()
        pending = self.calibrated_request(complete=False)
        self.now += 1
        self.balances["alpha"].update(used="11", remaining="89")
        self.pool.refresh_one("alpha", "switch")
        self.now += 1
        self.pool.finish(pending, "completed", {"usage": {"input_tokens": 1000,
            "input_tokens_details": {"cached_tokens": 800}, "output_tokens": 100}})
        self.calibrated_request()
        self.now += 1
        self.balances["alpha"].update(used="13", remaining="87")
        self.pool.refresh_one("alpha", "switch")
        self.config.calibration_exclusive = True
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        samples = self.pool.report()["calibration_samples"]
        self.assertEqual([(s["amount"], s["input_tokens"]) for s in samples], [("3", 3000)])

    def test_success_without_usage_still_counts_for_model_attribution(self):
        self.start_calibration()
        self.calibrated_request()
        self.pool.finish(self.calibrated_request("other", complete=False), "completed")
        self.balances["alpha"].update(used="12", remaining="88")
        self.pool.refresh_one("alpha", "switch")
        self.assertEqual(self.pool.report()["calibration_samples"][0]["status"], "mixed_models")

    def test_missing_cache_read_is_unknown(self):
        self.start_calibration()
        self.calibrated_request()
        self.pool.finish(self.calibrated_request(complete=False), "completed",
                         {"usage": {"input_tokens": 3000, "output_tokens": 100}})
        self.balances["alpha"].update(used="12", remaining="88")
        self.pool.refresh_one("alpha", "switch")
        report = self.pool.report()
        self.assertEqual(report["budget"]["workload"]["cache_hit_rate"], 0.8)
        self.assertEqual(report["calibration_samples"][0]["anomalies"], 1)

    def test_legacy_sample_recounts_anomalies(self):
        self.start_calibration()
        for _ in range(8):
            self.calibrated_request()
        for code in (402, 403, 502, 503):
            self.pool.finish(self.calibrated_request(complete=False), "upstream_rejected_%d" % code)
        self.balances["alpha"].update(used="12", remaining="88")
        self.pool.refresh_one("alpha", "switch")
        self.pool.db.executescript("""
            CREATE TABLE legacy AS SELECT id,account,model,start,end,period,12 AS requests,
                input_tokens,cached_tokens,cache_write_tokens,output_tokens,amount,currency,
                'incomplete_usage' AS status FROM calibration_samples;
            DROP TABLE calibration_samples;
            ALTER TABLE legacy RENAME TO calibration_samples;
        """)
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        sample = self.pool.report()["calibration_samples"][0]
        self.assertEqual((sample["requests"], sample["anomalies"], sample["risk"]), (9, 1, "high"))

    def test_calibration_waits_for_idle_and_delayed_bill(self):
        self.start_calibration()
        ident = self.calibrated_request(complete=False)
        self.now += 1800
        self.pool.refresh_one("alpha", "weekly")
        self.assertEqual(self.pool.report()["calibration_samples"], [])
        self.pool.finish(ident, "response.completed", {"usage": {"input_tokens": 100, "output_tokens": 10}})
        self.pool.refresh_one("alpha", "weekly")
        self.assertEqual(self.pool.report()["calibration_samples"], [])
        self.now += 121
        self.pool.refresh_one("alpha", "weekly")
        self.assertEqual(self.pool.report()["calibration_samples"], [])
        self.balances["alpha"].update(used="11", remaining="89")
        self.now += 1800
        self.pool.refresh_one("alpha", "weekly")
        self.assertEqual(self.pool.report()["calibration_samples"][0]["amount"], "1")

    def test_calibration_anchor_survives_failed_query_and_restart(self):
        self.start_calibration()
        self.calibrated_request()
        self.balances["alpha"] = PoolError("temporary failure")
        self.now += 121
        self.pool.refresh_one("alpha", "switch")
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.pool.refresh_due()
        self.assertEqual(self.calls, ["alpha"])
        self.now += 1800
        self.balances["alpha"] = {"total": "100", "used": "11", "remaining": "89", "period_id": "period-one", "currency": "USD"}
        self.pool.refresh_one("alpha", "switch")
        self.assertEqual(self.calls, ["alpha", "alpha"])
        self.assertEqual(self.pool.report()["calibration_samples"][0]["amount"], "1")

    def test_calibration_never_uses_old_period_or_shared_account(self):
        self.start_calibration()
        self.calibrated_request()
        self.now += 121
        self.balances["alpha"].update(used="1", remaining="99", period_id="new")
        self.pool.refresh_one("alpha", "switch")
        self.assertEqual(self.pool.report()["calibration_samples"], [])
        self.config.calibration_exclusive = False
        self.calls.clear()
        self.now += 1800
        self.calibrated_request()
        self.now += 121
        self.pool.refresh_one("alpha", "switch")
        self.assertEqual(self.pool.report()["calibration_samples"], [])

    def test_exhaustion_rejection_is_excluded_from_switch_calibration(self):
        self.start_calibration()
        self.calibrated_request()
        rejected = self.calibrated_request(complete=False)
        self.pool.finish(rejected, "balance_exhausted")
        self.balances["alpha"].update(used="100", remaining="0")
        self.pool.refresh_one("alpha", "switch")
        sample = self.pool.report()["calibration_samples"][0]
        self.assertEqual(sample["status"], "accepted")
        self.assertEqual(sample["requests"], 1)

    def test_balance_calibration_supports_cache_write_usage(self):
        self.start_calibration()
        self.calibrated_request(written=199)
        self.balances["alpha"].update(used="11", remaining="89")
        self.pool.refresh_one("alpha", "switch")
        sample = self.pool.report()["calibration_samples"][0]
        self.assertEqual(sample["status"], "accepted")
        self.assertEqual(sample["cache_write_tokens"], 199)


if __name__ == "__main__":
    unittest.main()
