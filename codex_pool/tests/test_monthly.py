import datetime as dt
import json
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from codex_pool.config import PoolError
from codex_pool.state import Pool, refresh_boundary, refresh_schedule
from support import fixture


class MonthlyTests(unittest.TestCase):
    def setUp(self):
        self.temp, self.config, self.balances = fixture()
        self.addCleanup(self.temp.cleanup)
        self.now = dt.datetime(2026, 12, 31, 12).timestamp()
        self.calls = []
        for value in self.balances.values():
            value.update(period_id="budget:2026-12", billing_month="2026-12")

        def query(account):
            self.calls.append(account)
            result = self.balances[account]
            if isinstance(result, Exception):
                raise result
            return result.copy()

        self.query = query
        self.pool = Pool(self.config, query, lambda: self.now)
        self.addCleanup(lambda: self.pool.close())
        sleeper = patch("codex_pool.state.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_total_includes_all_accounts_and_replaces_cumulative_values(self):
        self.balances["beta"].update(used="25", remaining="75")
        self.pool.refresh_due()
        self.assertEqual(self.pool.monthly_actual("2026-12")["confirmed_total"], "45")
        self.balances["beta"].update(used="40", remaining="60")
        self.pool.refresh_one("beta", "switch")
        ledger = self.pool.monthly_actual("2026-12")
        self.assertEqual(ledger["confirmed_total"], "60")
        self.assertEqual(ledger["known_accounts"], 3)
        self.assertTrue(ledger["complete"])
        self.assertFalse(ledger["finalized"])
        ident = self.pool.begin("one", "alpha", "test-model", "/v1/responses")
        with self.pool.db:
            self.pool.db.execute("UPDATE requests SET estimated_cost='999999',actual_cost='500' WHERE id=?", (ident,))
        self.assertEqual(self.pool.monthly_actual("2026-12"), ledger)
        self.calls.clear()
        report = self.pool.report(month="2026-12")
        self.pool.status()
        self.assertEqual(set(report), {"monthly_actual"})
        self.assertNotIn("estimated", json.dumps(report))
        self.assertEqual(self.calls, [])

    def test_partial_account_consumption_survives_monthly_reset_and_restart(self):
        self.balances["beta"].update(used="35", remaining="65")
        self.pool.refresh_due()
        self.now = dt.datetime(2027, 1, 1).timestamp()
        for value in self.balances.values():
            value.update(period_id="budget:2027-01", billing_month="2027-01", used="0", remaining="100")
        self.assertTrue(self.pool.refresh_due())
        old = self.pool.monthly_actual("2026-12")
        self.assertEqual(old["confirmed_total"], "55")
        self.assertFalse(old["finalized"])
        self.assertCountEqual(old["unsettled_accounts"], ["alpha", "beta", "reserve"])
        self.assertEqual(self.pool.monthly_actual("2027-01")["confirmed_total"], "0")
        self.assertIn("2026-12", self.pool.status()["monthly_unsettled"])
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.assertEqual(self.pool.monthly_actual("2026-12"), old)
        self.assertFalse(self.pool.refresh_due())

    def test_failed_query_is_visible_and_old_amount_is_not_zeroed(self):
        self.pool.refresh_due()
        self.now += 86400
        self.balances["beta"] = PoolError("private upstream detail")
        for account in ("alpha", "reserve"):
            self.balances[account].update(period_id="budget:2027-01", billing_month="2027-01")
        self.pool.refresh_due()
        status = self.pool.status()
        beta = next(a for a in status["accounts"] if a["id"] == "beta")
        self.assertTrue(beta["quota_error"])
        self.assertTrue(beta["stale"])
        self.assertEqual(beta["error_kind"], "quota_query_failed")
        self.assertEqual(beta["last_attempt"], self.now)
        self.assertNotIn("private upstream detail", json.dumps(status))
        self.assertEqual(self.pool.monthly_actual("2026-12")["confirmed_total"], "30")
        new = self.pool.monthly_actual("2027-01")
        self.assertEqual(new["missing_accounts"], ["beta"])
        self.assertEqual(new["confirmed_total"], "20")
        self.assertFalse(new["complete"])

    def test_upstream_old_period_at_midnight_keeps_pending_and_updates_old_month(self):
        self.pool.refresh_due()
        self.now = dt.datetime(2027, 1, 1).timestamp()
        self.balances["beta"].update(used="35", remaining="65")
        self.pool.refresh_due()
        self.assertEqual(self.pool.monthly_actual("2026-12")["confirmed_total"], "55")
        self.assertIsNone(self.pool.monthly_actual("2027-01")["confirmed_total"])
        for a in self.pool.status()["accounts"]:
            self.assertEqual(a["error_kind"], "period_not_rolled_over")
            self.assertFalse(a["refresh_complete"])
        self.assertFalse(self.pool.refresh_due())

    def test_daily_and_monday_refreshes_are_distinct_and_restart_safe(self):
        self.pool.refresh_due()
        self.now = dt.datetime(2027, 1, 4).timestamp()
        for value in self.balances.values():
            value.update(period_id="budget:2027-01", billing_month="2027-01")
        self.assertTrue(self.pool.refresh_due())
        self.assertEqual(refresh_schedule(self.now)["next_due"], dt.datetime(2027, 1, 4, 8).timestamp())
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.assertFalse(self.pool.refresh_due())
        self.now += 8 * 3600
        self.assertTrue(self.pool.refresh_due())
        self.assertEqual(refresh_boundary(self.now), self.now)
        self.assertFalse(self.pool.refresh_due())
        self.assertEqual(len(self.calls), 9)

    def test_refresh_schedule_uses_2300_and_monday_0800(self):
        cases = [
            ((2026, 12, 31, 22, 59, 59), (2026, 12, 30, 23), (2026, 12, 31, 23), "daily"),
            ((2026, 12, 31, 23), (2026, 12, 31, 23), (2027, 1, 1, 23), "daily"),
            ((2027, 1, 1, 0), (2026, 12, 31, 23), (2027, 1, 1, 23), "daily"),
            ((2027, 1, 1, 23), (2027, 1, 1, 23), (2027, 1, 2, 23), "monthly"),
            ((2027, 1, 2, 0), (2027, 1, 1, 23), (2027, 1, 2, 23), "monthly"),
            ((2027, 1, 3, 23), (2027, 1, 3, 23), (2027, 1, 4, 8), "daily"),
            ((2027, 1, 4, 0), (2027, 1, 3, 23), (2027, 1, 4, 8), "daily"),
            ((2027, 1, 4, 8), (2027, 1, 4, 8), (2027, 1, 4, 23), "weekly"),
            ((2027, 1, 4, 23), (2027, 1, 4, 23), (2027, 1, 5, 23), "daily"),
        ]
        for now, cycle, next_due, reason in cases:
            with self.subTest(now=now):
                self.assertEqual(refresh_schedule(dt.datetime(*now).timestamp()), {
                    "cycle": dt.datetime(*cycle).timestamp(),
                    "next_due": dt.datetime(*next_due).timestamp(), "reason": reason})

    def test_daily_refresh_runs_at_2300_without_repeating_at_midnight_or_restart(self):
        self.pool.refresh_due()
        self.calls.clear()
        self.now = dt.datetime(2026, 12, 31, 22, 59, 59).timestamp()
        self.assertFalse(self.pool.refresh_due())
        self.now += 1
        self.assertTrue(self.pool.refresh_due())
        self.assertCountEqual(self.calls, self.balances)
        self.calls.clear()
        self.now = dt.datetime(2027, 1, 1).timestamp()
        self.assertFalse(self.pool.refresh_due())
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.assertFalse(self.pool.refresh_due())
        self.assertEqual(self.calls, [])

    def test_background_retry_does_not_block_cached_healthy_binding(self):
        self.pool.choose("one")
        self.now += 3600
        entered, release = threading.Event(), threading.Event()

        def slow_query(account):
            if account == "reserve":
                entered.set()
                release.wait(5)
                raise PoolError("synthetic slow failure")
            return self.query(account)

        self.pool.query = slow_query
        # Simulate a pending retry in the current scheduled sweep.
        with self.pool.db:
            self.pool.db.execute("UPDATE refresh_accounts SET complete=0,attempts=20 WHERE account='reserve'")
        with ThreadPoolExecutor(max_workers=2) as executor:
            future = executor.submit(self.pool.refresh_due)
            self.assertTrue(entered.wait(2))
            try:
                self.assertEqual(executor.submit(self.pool.choose, "one").result(timeout=1), "alpha")
                self.assertTrue(self.pool.status()["refresh_in_progress"])
            finally:
                release.set()
            self.assertTrue(future.result(timeout=2))

    def test_confirmed_history_settles_month_and_preserves_corrections(self):
        self.pool.refresh_due()
        self.now = dt.datetime(2027, 1, 1).timestamp()
        for value in self.balances.values():
            old = dict(value, finalized=True, used="20", remaining="80")
            value.update(period_id="budget:2027-01", billing_month="2027-01", used="0", remaining="100", history=[old])
        self.pool.refresh_due()
        self.assertEqual(self.pool.monthly_actual("2026-12")["confirmed_total"], "60")
        self.assertTrue(self.pool.monthly_actual("2026-12")["finalized"])
        self.balances["beta"]["history"][0].update(used="15", remaining="85")
        self.pool.refresh_one("beta", "switch")
        self.assertEqual(self.pool.monthly_actual("2026-12")["confirmed_total"], "55")
        self.assertEqual(self.pool.status()["monthly_unsettled"], [])

    def test_removed_accounts_remain_in_historical_total(self):
        self.pool.refresh_due()
        self.pool.close()
        self.config.accounts = self.config.accounts[:2]
        self.pool = Pool(self.config, self.query, lambda: self.now)
        ledger = self.pool.monthly_actual("2026-12")
        self.assertEqual(ledger["expected_accounts"], 3)
        self.assertEqual(ledger["confirmed_total"], "30")

    def test_one_historical_account_cannot_be_reported_as_complete_pool(self):
        self.balances["beta"]["history"] = [dict(self.balances["beta"], period_id="budget:2026-11",
                                                billing_month="2026-11", finalized=True)]
        self.pool.refresh_one("beta", "daily")
        ledger = self.pool.monthly_actual("2026-11")
        self.assertEqual(ledger["confirmed_total"], "10")
        self.assertEqual(ledger["known_accounts"], 1)
        self.assertEqual(ledger["expected_accounts"], 3)
        self.assertFalse(ledger["finalized"])

    def test_missing_data_and_invalid_month_never_become_zero(self):
        ledger = self.pool.monthly_actual("2026-12")
        self.assertIsNone(ledger["confirmed_total"])
        self.assertEqual(ledger["expected_accounts"], 3)
        self.assertFalse(ledger["complete"])
        for month in ("2026-13", "2027-01", "26-12", "2026-1", "0000-01", "2026-12\n"):
            with self.assertRaises(ValueError):
                self.pool.monthly_actual(month)

    def test_nonmonthly_legacy_quota_is_not_mislabeled_as_monthly_spending(self):
        for value in self.balances.values():
            value.pop("billing_month")
            value["period_id"] = "2026-W53"
        self.pool.refresh_due()
        self.assertIsNone(self.pool.monthly_actual("2026-12")["confirmed_total"])
        for a in self.pool.status()["accounts"]:
            self.assertEqual(a["monthly_error"], "monthly_period_unknown")
            self.assertFalse(a["quota_error"])

    def test_interrupted_legacy_schema_migration_repairs_columns_and_backfill(self):
        self.pool.close()
        database = self.config.state_dir / "pool.sqlite3"
        with sqlite3.connect(str(database)) as db:
            db.execute("DROP TABLE snapshots")
            db.execute("DELETE FROM meta WHERE key='monthly_migration_v1'")
            db.execute("DELETE FROM monthly_members")
            db.execute("CREATE TABLE snapshots (id INTEGER PRIMARY KEY,account TEXT,checked REAL,total TEXT,used TEXT,"
                       "remaining TEXT,period TEXT,currency TEXT,reason TEXT,billing_month TEXT)")
            db.execute("INSERT INTO snapshots VALUES (1,'beta',?,'100','35','65','budget:2026-12','USD','weekly',NULL)", (self.now,))
            db.execute("INSERT INTO snapshots VALUES (2,'alpha',?,'100','10','90','opaque-budget','USD','daily','2026-12')", (self.now,))
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.assertIn("finalized", {r[1] for r in self.pool.db.execute("PRAGMA table_info(snapshots)")})
        self.assertEqual(self.pool.status()["monthly_actual"]["confirmed_total"], "45")
        self.assertEqual(self.pool.monthly_actual("2026-12")["expected_accounts"], 3)
        self.pool.close()
        self.pool = Pool(self.config, self.query, lambda: self.now)
        self.assertEqual(self.pool.monthly_actual("2026-12")["confirmed_total"], "45")

    def test_invalid_quota_snapshot_preserves_last_confirmed_spend(self):
        self.pool.refresh_due()
        self.balances["beta"].update(used="invalid")
        self.assertFalse(self.pool.refresh_one("beta", "daily"))
        status = self.pool.status()
        self.assertEqual(next(a for a in status["accounts"] if a["id"] == "beta")["error_kind"], "invalid_quota_snapshot")
        self.assertEqual(status["monthly_actual"]["confirmed_total"], "30")
        self.assertFalse(status["monthly_actual"]["complete"])
        self.balances["beta"].update(used="10", billing_month="2026-11")
        self.assertFalse(self.pool.refresh_one("beta", "daily"))
        self.assertIsNone(self.pool.monthly_actual("2026-11")["confirmed_total"])


if __name__ == "__main__":
    unittest.main()
