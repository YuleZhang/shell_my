"""Persistent affinity, refresh scheduling, and an append-only usage ledger."""

import datetime as dt
import json
import os
import sqlite3
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from .config import PoolError, money
from .report import budget_report, risk_level
from .monthly import monthly_report, period_month, valid_month


USAGE_FIELDS = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens")
MIN_BINDING_SECONDS = 12 * 3600
QUOTA_TIMEOUT_SECONDS = 30
QUOTA_MAX_ATTEMPTS = 21  # Initial query plus at most twenty retries per account.
QUOTA_RETRY_DELAY_SECONDS = 2
CALIBRATION_SETTLE_SECONDS = 120


def week_boundary(now):
    local = dt.datetime.fromtimestamp(now)
    monday = (local - dt.timedelta(days=local.weekday())).replace(
        hour=8, minute=0, second=0, microsecond=0)
    if local < monday:
        monday -= dt.timedelta(days=7)
    return monday.timestamp()


def refresh_boundary(now):
    daily = dt.datetime.fromtimestamp(now).replace(hour=23, minute=0, second=0, microsecond=0)
    if daily.timestamp() > now:
        daily -= dt.timedelta(days=1)
    return max(daily.timestamp(), week_boundary(now))


def refresh_schedule(now):
    local = dt.datetime.fromtimestamp(now)
    daily = local.replace(hour=23, minute=0, second=0, microsecond=0)
    boundary = refresh_boundary(now)
    reason = "weekly" if boundary == week_boundary(now) else (
        "monthly" if dt.datetime.fromtimestamp(boundary).day == 1 else "daily")
    if daily.timestamp() <= now:
        daily += dt.timedelta(days=1)
    weekly = dt.datetime.fromtimestamp(week_boundary(now)) + dt.timedelta(days=7)
    next_due = min(daily.timestamp(), weekly.timestamp())
    return {"cycle": boundary, "reason": reason, "next_due": next_due}


def query_quota(config, account):
    payload = {"account": account, "api_key": config.keys[account],
               "upstream_base_url": config.upstream}
    try:
        result = subprocess.run(config.quota_command, input=json.dumps(payload),
                                text=True, capture_output=True, timeout=QUOTA_TIMEOUT_SECONDS, check=False)
        if result.returncode or len(result.stdout) > 1048576:
            raise PoolError("Quota adapter failed")
        data = json.loads(result.stdout, parse_float=Decimal)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise PoolError("Quota adapter failed; check its private configuration") from None


class Pool:
    def __init__(self, config, query=None, clock=time.time):
        self.config, self.clock = config, clock
        self.query = query or (lambda account: query_quota(config, account))
        self.lock = threading.RLock()
        self.route_lock = threading.RLock()
        self.quota_locks = {a["id"]: threading.Lock() for a in config.accounts}
        self.refresh_done = threading.Event()
        self.refresh_done.set()
        config.prepare_state()
        self.db = sqlite3.connect(str(config.state_dir / "pool.sqlite3"), check_same_thread=False)
        os.chmod(config.state_dir / "pool.sqlite3", 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS refresh_accounts (
                account TEXT PRIMARY KEY, attempts INTEGER NOT NULL, complete INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY, priority TEXT NOT NULL,
                total TEXT, used TEXT, remaining TEXT, period TEXT, checked REAL,
                quota_error INTEGER NOT NULL DEFAULT 0, exhausted INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS bindings (
                family TEXT PRIMARY KEY, account TEXT NOT NULL, bound REAL NOT NULL, seen REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions (session TEXT PRIMARY KEY NOT NULL, family TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, started REAL NOT NULL, finished REAL,
                family TEXT NOT NULL, account TEXT NOT NULL, model TEXT NOT NULL, requested_model TEXT NOT NULL,
                endpoint TEXT NOT NULL, outcome TEXT NOT NULL,
                input_tokens INTEGER, cached_tokens INTEGER, cache_write_tokens INTEGER, output_tokens INTEGER,
                reasoning_tokens INTEGER, actual_cost TEXT, estimated_cost TEXT,
                currency TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY, account TEXT NOT NULL, checked REAL NOT NULL,
                total TEXT NOT NULL, used TEXT NOT NULL, remaining TEXT NOT NULL,
                period TEXT NOT NULL, currency TEXT NOT NULL, reason TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS monthly_members (
                month TEXT NOT NULL, account TEXT NOT NULL, PRIMARY KEY(month, account));
            CREATE TABLE IF NOT EXISTS reconciliations (
                account TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL,
                actual_delta TEXT NOT NULL, currency TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS switches (
                family TEXT NOT NULL, old_account TEXT NOT NULL, new_account TEXT NOT NULL,
                at REAL NOT NULL, reason TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS request_diagnostics (
                request_id TEXT PRIMARY KEY, phase TEXT NOT NULL, exception_type TEXT,
                errno INTEGER, upstream_status INTEGER, received_bytes INTEGER NOT NULL,
                event_count INTEGER NOT NULL, terminal_event TEXT, last_event TEXT);
            CREATE TABLE IF NOT EXISTS calibration_anchors (
                account TEXT PRIMARY KEY, checked REAL NOT NULL, used TEXT NOT NULL,
                total TEXT NOT NULL, period TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS calibration_samples (
                id INTEGER PRIMARY KEY, account TEXT NOT NULL, model TEXT,
                start REAL NOT NULL, end REAL NOT NULL, period TEXT NOT NULL,
                requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
                cached_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL,
                amount TEXT NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL);
        """)
        if "cache_write_tokens" not in {r[1] for r in self.db.execute("PRAGMA table_info(calibration_samples)")}:
            self.db.execute("ALTER TABLE calibration_samples ADD COLUMN cache_write_tokens INTEGER NOT NULL DEFAULT 0")
        if "anomalies" not in {r[1] for r in self.db.execute("PRAGMA table_info(calibration_samples)")}:
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute("ALTER TABLE calibration_samples ADD COLUMN anomalies INTEGER NOT NULL DEFAULT 0")
                for sample in self.db.execute("SELECT id,account,start,end FROM calibration_samples").fetchall():
                    rows, _, anomalies = self._window(sample["account"], sample["start"], sample["end"])
                    self.db.execute("UPDATE calibration_samples SET requests=?, anomalies=? WHERE id=?",
                                    (len(rows), anomalies, sample["id"]))
        if "effort" not in {r[1] for r in self.db.execute("PRAGMA table_info(requests)")}:
            self.db.execute("ALTER TABLE requests ADD COLUMN effort TEXT")
        for column, kind in (("last_attempt", "REAL"), ("error_kind", "TEXT")):
            if column not in {r[1] for r in self.db.execute("PRAGMA table_info(accounts)")}:
                self.db.execute("ALTER TABLE accounts ADD COLUMN %s %s" % (column, kind))
        for column, kind in (("billing_month", "TEXT"), ("finalized", "INTEGER NOT NULL DEFAULT 0")):
            if column not in {r[1] for r in self.db.execute("PRAGMA table_info(snapshots)")}:
                self.db.execute("ALTER TABLE snapshots ADD COLUMN %s %s" % (column, kind))
        migrate_months = not self.db.execute("SELECT 1 FROM meta WHERE key='monthly_migration_v1'").fetchone()
        with self.db:
            for account in config.accounts:
                self.db.execute("INSERT INTO accounts(id,priority) VALUES (?,?) "
                                "ON CONFLICT(id) DO UPDATE SET priority=excluded.priority",
                                (account["id"], account.get("priority", "normal")))
            if migrate_months:
                for row in self.db.execute("SELECT id,period FROM snapshots WHERE billing_month IS NULL").fetchall():
                    self.db.execute("UPDATE snapshots SET billing_month=? WHERE id=?", (period_month(row["period"]), row["id"]))
                # Legacy snapshots cannot identify when a missing account joined; keep coverage conservative.
                self.db.execute("INSERT OR IGNORE INTO monthly_members SELECT DISTINCT s.billing_month,a.id "
                                "FROM snapshots s CROSS JOIN accounts a WHERE s.billing_month IS NOT NULL")
                self.db.execute("INSERT INTO meta VALUES ('monthly_migration_v1','complete')")
            self.db.executemany("INSERT OR IGNORE INTO monthly_members VALUES (?,?)",
                                [(dt.datetime.fromtimestamp(clock()).strftime("%Y-%m"), a["id"]) for a in config.accounts])
            self.db.execute("UPDATE requests SET outcome='interrupted', finished=? "
                            "WHERE outcome='in_flight'", (clock(),))
            if getattr(config, "calibration_exclusive", False):
                for account in config.accounts:
                    self._backfill(account["id"])
        self.ids = {account["id"] for account in config.accounts}

    def close(self):
        self.db.close()

    def refresh_one(self, account, reason):
        with self.quota_locks[account]:
            return self._refresh_one(account, reason)

    def _refresh_one(self, account, reason):
        query_started = self.clock()
        with self.lock, self.db:
            self.db.execute("UPDATE accounts SET last_attempt=? WHERE id=?", (query_started, account))
        try:
            data = self.query(account)
        except PoolError:
            with self.lock, self.db:
                self.db.execute("UPDATE accounts SET quota_error=1,error_kind='quota_query_failed' WHERE id=?", (account,))
            return False
        try:
            total, used, remaining = (money(data[key]) for key in ("total", "used", "remaining"))
            period = data["period_id"]
            if (data["currency"] != self.config.currency or not isinstance(period, str)
                    or not period or len(period) > 128
                    or remaining != max(total - used, Decimal(0))):
                raise PoolError("Invalid quota snapshot")
            month = data.get("billing_month", period_month(period))
            if month is not None and (not valid_month(month) or month > dt.datetime.fromtimestamp(self.clock()).strftime("%Y-%m")):
                raise ValueError
            if period_month(period) and month != period_month(period):
                raise ValueError
            history = data.get("history", [])
            if not isinstance(history, list) or len(history) > 120:
                raise ValueError
            normalized = []
            for item in history:
                hm = item["billing_month"]
                ht, hu, hr = (money(item[k]) for k in ("total", "used", "remaining"))
                hp, hf = item["period_id"], item["finalized"]
                if (not valid_month(hm) or hm >= dt.datetime.fromtimestamp(self.clock()).strftime("%Y-%m")
                        or item["currency"] != self.config.currency or type(hf) is not bool
                        or not isinstance(hp, str) or not hp or len(hp) > 128
                        or (period_month(hp) and period_month(hp) != hm)
                        or hr != max(ht - hu, Decimal(0))):
                    raise ValueError
                normalized.append((str(ht), str(hu), str(hr), hp, hm, int(hf)))
        except (PoolError, KeyError, TypeError, ValueError, AttributeError):
            with self.lock, self.db:
                self.db.execute("UPDATE accounts SET quota_error=1,error_kind='invalid_quota_snapshot' WHERE id=?", (account,))
            return False
        with self.lock:
            now = self.clock()
            old = self.db.execute("SELECT * FROM accounts WHERE id=?", (account,)).fetchone()
            with self.db:
                if (old["checked"] is not None and old["period"] == period
                        and money(old["total"]) == total):
                    self.db.execute("INSERT INTO reconciliations VALUES (?,?,?,?,?)",
                                    (account, old["checked"], now, str(used - money(old["used"])),
                                     self.config.currency))
                self.db.execute("INSERT INTO snapshots(account,checked,total,used,remaining,period,currency,reason,billing_month) "
                                "VALUES (?,?,?,?,?,?,?,?,?)", (account, now, str(total), str(used),
                                str(remaining), period, self.config.currency, reason, month))
                for ht, hu, hr, hp, hm, hf in normalized:
                    self.db.execute("INSERT INTO snapshots(account,checked,total,used,remaining,period,currency,reason,billing_month,finalized) "
                                    "VALUES (?,?,?,?,?,?,?,?,?,?)", (account, now, ht, hu, hr, hp, self.config.currency, "history", hm, hf))
                    if not self.db.execute("SELECT 1 FROM monthly_members WHERE month=?", (hm,)).fetchone():
                        self.db.executemany("INSERT OR IGNORE INTO monthly_members VALUES (?,?)",
                                            [(hm, alias) for alias in sorted(self.ids)])
                    self.db.execute("INSERT OR IGNORE INTO monthly_members VALUES (?,?)", (hm, account))
                if month:
                    self.db.execute("INSERT OR IGNORE INTO monthly_members VALUES (?,?)", (month, account))
                stale_period = month is not None and month != dt.datetime.fromtimestamp(now).strftime("%Y-%m")
                exhausted = remaining == 0 or (old["exhausted"] and old["period"] == period)
                self.db.execute("UPDATE accounts SET total=?, used=?, remaining=?, period=?, checked=?, "
                                "quota_error=?,error_kind=?, exhausted=? WHERE id=?", (str(total), str(used),
                                str(remaining), period, now, int(stale_period), "period_not_rolled_over" if stale_period else None,
                                int(exhausted), account))
                if reason in ("initial", "weekly", "daily", "monthly", "manual"):
                    self.db.execute("UPDATE refresh_accounts SET complete=? WHERE account=?", (int(not stale_period), account))
                self._calibrate(account, query_started, now, used, total, period, reason)
            return not stale_period

    def _backfill(self, account):
        # Bootstrap only unpriced history, never overlap a live calibration window.
        if self.db.execute("SELECT 1 FROM calibration_samples WHERE account=?", (account,)).fetchone():
            return
        anchor = self.db.execute("SELECT checked FROM calibration_anchors WHERE account=?", (account,)).fetchone()
        snapshots = self.db.execute("SELECT * FROM snapshots s WHERE account=? AND currency=? AND checked<=? "
                                    "AND NOT EXISTS (SELECT 1 FROM requests r WHERE r.account=s.account "
                                    "AND r.started<s.checked AND (r.finished IS NULL OR r.finished>s.checked)) "
                                    "ORDER BY checked,id", (account, self.config.currency,
                                    anchor["checked"] if anchor else self.clock())).fetchall()
        if not snapshots or (anchor and snapshots[0]["checked"] == anchor["checked"]):
            return
        start = snapshots[0]
        for end in snapshots[1:]:
            if start["period"] == end["period"] and money(start["total"]) == money(end["total"]):
                if money(start["used"]) == money(end["used"]):
                    continue
                self._sample(account, start, end["checked"], money(end["used"]))
            start = end
        if not anchor:
            self.db.execute("INSERT INTO calibration_anchors VALUES (?,?,?,?,?)",
                            (account, start["checked"], start["used"], start["total"], start["period"]))

    def _calibrate(self, account, query_started, now, used, total, period, reason):
        if not getattr(self.config, "calibration_exclusive", False):
            self.db.execute("DELETE FROM calibration_anchors WHERE account=?", (account,))
            return
        cutoff = query_started if reason == "switch" else query_started - CALIBRATION_SETTLE_SECONDS
        recent = self.db.execute("SELECT COUNT(*) FROM requests WHERE account=? AND "
                                "(finished IS NULL OR finished>?)", (account, cutoff)).fetchone()[0]
        # Keep the earlier anchor while billing may still be settling.
        if recent:
            return
        anchor = self.db.execute("SELECT * FROM calibration_anchors WHERE account=?", (account,)).fetchone()
        if anchor and anchor["period"] == period and money(anchor["total"]) == total:
            if not self._sample(account, anchor, now, used):
                return
        self.db.execute("INSERT OR REPLACE INTO calibration_anchors VALUES (?,?,?,?,?)",
                        (account, now, str(used), str(total), period))

    def _window(self, account, start, end):
        rows = self.db.execute("SELECT * FROM requests WHERE account=? AND started>=? AND started<=? "
                               "AND outcome NOT IN ('balance_exhausted','upstream_rejected_402',"
                               "'upstream_rejected_403','upstream_rejected_502')",
                               (account, start, end)).fetchall()
        known = [r for r in rows if all(r[k] is not None for k in USAGE_FIELDS)]
        anomalies = len(rows) - sum(r["outcome"] in ("completed", "response.completed") for r in known)
        return rows, known, anomalies

    def _sample(self, account, anchor, now, used):
        rows, known, anomalies = self._window(account, anchor["checked"], now)
        delta = used - money(anchor["used"])
        if delta == 0:
            return not rows  # Keep the earlier anchor while billing may be delayed.
        models = {r["model"] for r in rows if r["outcome"] in ("completed", "response.completed")
                  or r["input_tokens"] or r["output_tokens"]}
        status = "accepted"
        if not rows:
            status = "unattributed_charge"
        elif delta < 0:
            status = "billing_correction"
        elif any(r["finished"] is None or r["finished"] > now for r in rows) or not known:
            status = "incomplete_usage"
        elif len(models) > 1:
            status = "mixed_models"
        elif not any(r["input_tokens"] or r["output_tokens"] for r in known):
            status = "no_tokens"
        self.db.execute("INSERT INTO calibration_samples(account,model,start,end,period,requests,"
                        "input_tokens,cached_tokens,cache_write_tokens,output_tokens,amount,currency,status,anomalies) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (account, next(iter(models)) if len(models) == 1 else None,
                         anchor["checked"], now, anchor["period"], len(rows),
                         *(sum(r[k] for r in known) for k in USAGE_FIELDS), str(delta),
                         self.config.currency, status, anomalies))
        return True

    def refresh_due(self, force=False, background=False):
        with self.lock:
            if not self.refresh_done.is_set():
                return False
            schedule = refresh_schedule(self.clock())
            boundary = str(schedule["cycle"])
            old = self.db.execute("SELECT value FROM meta WHERE key='refresh_cycle'").fetchone()
            with self.db:
                self.db.executemany("INSERT OR IGNORE INTO monthly_members VALUES (?,?)",
                                    [(dt.datetime.fromtimestamp(self.clock()).strftime("%Y-%m"), account) for account in sorted(self.ids)])
                if force or not old or old[0] != boundary:
                    self.db.execute("DELETE FROM refresh_accounts")
                    self.db.executemany("INSERT INTO refresh_accounts VALUES (?,0,0)",
                                        [(account,) for account in sorted(self.ids)])
                else:
                    # Upgrade an earlier sweep without querying successful accounts again.
                    self.db.execute("INSERT OR IGNORE INTO refresh_accounts "
                                    "SELECT id, CASE WHEN checked IS NOT NULL OR quota_error THEN 1 ELSE 0 END, "
                                    "CASE WHEN checked>=? AND quota_error=0 THEN 1 ELSE 0 END FROM accounts",
                                    (float(boundary),))
                self.db.execute("INSERT OR REPLACE INTO meta VALUES ('refresh_week',?)", (str(week_boundary(self.clock())),))
                self.db.execute("INSERT OR REPLACE INTO meta VALUES ('refresh_cycle',?)", (boundary,))
            pending = [r[0] for r in self.db.execute(
                "SELECT account FROM refresh_accounts WHERE complete=0 AND attempts<? ORDER BY account",
                (QUOTA_MAX_ATTEMPTS,)) if r[0] in self.ids]
            if not pending:
                return False
            self.refresh_done.clear()

        def refresh(account):
            while True:
                with self.lock, self.db:
                    attempts = self.db.execute("SELECT attempts FROM refresh_accounts WHERE account=?",
                                               (account,)).fetchone()[0]
                    if attempts >= QUOTA_MAX_ATTEMPTS:
                        return
                    # Claim durably before I/O so a restart cannot reset the retry limit.
                    self.db.execute("UPDATE refresh_accounts SET attempts=attempts+1 WHERE account=?", (account,))
                if attempts:
                    time.sleep(QUOTA_RETRY_DELAY_SECONDS)
                if self.refresh_one(account, "manual" if force else schedule["reason"] if old else "initial"):
                    return

        def sweep():
            try:
                with ThreadPoolExecutor(max_workers=min(4, len(pending))) as workers:
                    list(workers.map(refresh, pending))
            finally:
                self.refresh_done.set()

        if background:
            try:
                threading.Thread(target=sweep, daemon=True).start()
            except Exception:
                self.refresh_done.set()
                raise
        else:
            sweep()
        return True

    def family(self, session, explicit=None, parent=None):
        session = session or ("group:" + explicit if explicit else None)
        if not session:
            raise PoolError("A session ID or explicit group is required")
        with self.lock, self.db:
            parent_row = self.db.execute("SELECT family FROM sessions WHERE session=?", (parent,)).fetchone() if parent else None
            old = self.db.execute("SELECT family FROM sessions WHERE session=?", (session,)).fetchone()
            if old:
                if explicit and old[0] != explicit:
                    raise PoolError("Session already belongs to another pool group")
                if parent_row and old[0] != parent_row[0]:
                    raise PoolError("Session already belongs to another parent family")
                return old[0]
            if explicit and parent_row and explicit != parent_row[0]:
                raise PoolError("Parent already belongs to another pool group")
            family = explicit
            if not family and parent:
                family = parent_row[0] if parent_row else parent
            family = family or session
            if parent and not parent_row and parent != session:
                self.db.execute("INSERT INTO sessions VALUES (?,?)", (parent, family))
            self.db.execute("INSERT INTO sessions VALUES (?,?)", (session, family))
            return family

    def _candidate(self, attempted=()):
        accounts = [dict(row) for row in self.db.execute("SELECT * FROM accounts") if row["id"] in self.ids]
        normal = [a for a in accounts if a["priority"] == "normal"]
        # Unknown or stale-positive primary balances must not activate reserve accounts.
        tier = normal if any(not a["exhausted"] for a in normal) else [
            a for a in accounts if a["priority"] == "low"]
        eligible = [a for a in tier if a["remaining"] is not None
                    and not a["exhausted"] and money(a["remaining"]) > 0 and a["id"] not in attempted]
        if not eligible:
            raise PoolError("No eligible account with a known positive balance; inspect pool status")

        def score(account):
            rows = self.db.execute("SELECT actual_cost,estimated_cost,input_tokens,output_tokens FROM requests "
                                   "WHERE account=? AND started>=?", (account["id"], account["checked"])).fetchall()
            cost = sum((money(r["actual_cost"] if r["actual_cost"] is not None else r["estimated_cost"] or 0)
                        for r in rows), Decimal(0))
            fraction = (money(account["used"]) + cost) / max(money(account["total"]), Decimal("0.000001"))
            active = self.db.execute("SELECT COUNT(*) FROM bindings WHERE account=? AND seen>=?",
                                     (account["id"], self.clock() - MIN_BINDING_SECONDS)).fetchone()[0]
            tokens = sum((r["input_tokens"] or 0) + (r["output_tokens"] or 0) for r in rows)
            return active, fraction, tokens, account["id"]

        return min(eligible, key=score)["id"]

    def choose(self, family, attempted=()):
        self.refresh_due()
        if not self.refresh_done.is_set():
            with self.lock:
                bound = self.db.execute("SELECT a.* FROM bindings b JOIN accounts a ON a.id=b.account "
                                        "WHERE b.family=?", (family,)).fetchone()
                cached_available = (bound is not None and bound["id"] in self.ids
                                    and bound["id"] not in attempted and not bound["exhausted"]
                                    and bound["remaining"] is not None and money(bound["remaining"]) > 0)
            if not cached_available and not self.refresh_done.wait(self.refresh_wait_seconds()):
                raise PoolError("Quota refresh is still in progress")
        with self.route_lock:
            return self._choose(family, attempted)

    def refresh_wait_seconds(self):
        per_account = QUOTA_MAX_ATTEMPTS * QUOTA_TIMEOUT_SECONDS + (QUOTA_MAX_ATTEMPTS - 1) * QUOTA_RETRY_DELAY_SECONDS
        return ((len(self.ids) + 3) // 4) * per_account + 10

    def _choose(self, family, attempted=()):
        with self.lock:
            old = self.db.execute("SELECT * FROM bindings WHERE family=?", (family,)).fetchone()
            if old:
                if old["account"] not in self.ids:
                    raise PoolError("Bound account was removed; restore it before resuming")
                account = self.db.execute("SELECT * FROM accounts WHERE id=?", (old["account"],)).fetchone()
                if not account["exhausted"] and old["account"] not in attempted:
                    with self.db:
                        self.db.execute("UPDATE bindings SET seen=? WHERE family=?", (self.clock(), family))
                    return old["account"]
        if old and old["account"] not in attempted:
            # Only the outgoing account is queried on a switch, never the destination.
            refreshed = self.refresh_one(old["account"], "switch")
            with self.lock:
                account = self.db.execute("SELECT * FROM accounts WHERE id=?", (old["account"],)).fetchone()
                if refreshed and not account["exhausted"]:
                    return old["account"]
        with self.lock:
            chosen = self._candidate(attempted)
            now = self.clock()
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO bindings VALUES (?,?,?,?)", (family, chosen, now, now))
                if old and old["account"] != chosen:
                    self.db.execute("INSERT INTO switches VALUES (?,?,?,?,?)",
                                    (family, old["account"], chosen, now, "zero_balance"))
            return chosen

    def exhausted(self, account):
        with self.lock, self.db:
            self.db.execute("UPDATE accounts SET exhausted=1 WHERE id=?", (account,))

    def begin(self, family, account, model, endpoint, effort=None):
        ident = uuid.uuid4().hex
        with self.lock, self.db:
            self.db.execute("INSERT INTO requests(id,started,family,account,model,requested_model,endpoint,outcome,currency,effort) "
                            "VALUES (?,?,?,?,?,?,?,'in_flight',?,?)", (ident, self.clock(), family, account,
                            model, model, endpoint, self.config.currency, effort))
        return ident

    def diagnose(self, ident, phase, error, status, received, events):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO request_diagnostics VALUES (?,?,?,?,?,?,?,?,?)",
                            (ident, phase, type(error).__name__ if error else None,
                             getattr(error, "errno", None), status, received, events.count,
                             events.outcome if events.response is not None else None, events.last_type))

    def finish(self, ident, outcome, response=None):
        response = response if isinstance(response, dict) else {}
        usage = response.get("usage")
        usage = usage if isinstance(usage, dict) else {}

        def count(value):
            return value if type(value) is int and value >= 0 else None

        inp, out = count(usage.get("input_tokens")), count(usage.get("output_tokens"))
        cached = usage.get("input_tokens_details") or {}
        reasoning = usage.get("output_tokens_details") or {}
        cache_write = count(cached.get("cache_write_tokens", 0)) if isinstance(cached, dict) and inp is not None else None
        cached = count(cached.get("cached_tokens")) if isinstance(cached, dict) and inp is not None else None
        reasoning = count(reasoning.get("reasoning_tokens")) if isinstance(reasoning, dict) else None
        if inp is not None and cached is not None and cached > inp:
            cached = None
        if inp is not None and cache_write is not None and cache_write > inp - (cached or 0):
            cache_write = None
        if out is not None and reasoning is not None and reasoning > out:
            reasoning = None
        actual = None
        if self.config.cost_field:
            value = response
            for part in self.config.cost_field.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            if value is not None:
                try:
                    actual = str(money(value))
                except PoolError:
                    pass
        with self.lock, self.db:
            row = self.db.execute("SELECT model,outcome FROM requests WHERE id=?", (ident,)).fetchone()
            if row is None or row["outcome"] != "in_flight":
                return
            actual_model = response.get("model")
            if not isinstance(actual_model, str) or not actual_model or len(actual_model) > 256:
                actual_model = row["model"]
            estimated = None
            rate = self.config.prices.get(actual_model)
            if rate and inp is not None and out is not None and cached is not None and cache_write == 0:
                estimated = str((money(rate["input"]) * (inp - cached)
                    + money(rate["cached_input"]) * cached + money(rate["output"]) * out) / 1000000)
            self.db.execute("UPDATE requests SET finished=?,outcome=?,model=?,input_tokens=?,cached_tokens=?,cache_write_tokens=?,"
                            "output_tokens=?,reasoning_tokens=?,actual_cost=?,estimated_cost=? WHERE id=?",
                            (self.clock(), outcome, actual_model, inp, cached, cache_write, out, reasoning, actual, estimated, ident))

    def status(self):
        with self.lock:
            now = self.clock()
            accounts = [dict(r) for r in self.db.execute(
                "SELECT a.*, COALESCE(r.attempts,0) AS refresh_attempts, "
                "COALESCE(r.complete,0) AS refresh_complete FROM accounts a "
                "LEFT JOIN refresh_accounts r ON r.account=a.id") if r["id"] in self.ids]
            for account in accounts:
                account["billing_month"] = period_month(account["period"])
                account["stale"] = bool(account["quota_error"] or account["checked"] is None
                                        or account["checked"] < refresh_boundary(now))
                snapshot = self.db.execute("SELECT billing_month FROM snapshots WHERE account=? AND reason!='history' "
                                           "ORDER BY checked DESC,id DESC LIMIT 1", (account["id"],)).fetchone()
                if snapshot:
                    account["billing_month"] = snapshot[0]
                account["monthly_error"] = "monthly_period_unknown" if account["checked"] is not None and not account["billing_month"] else None
            current = dt.datetime.fromtimestamp(now).strftime("%Y-%m")
            months = [r[0] for r in self.db.execute("SELECT DISTINCT month FROM monthly_members WHERE month<? ORDER BY month", (current,))]
            return {"currency": self.config.currency, "timezone": time.tzname[0],
                    "refresh_in_progress": not self.refresh_done.is_set(),
                    "refresh_max_attempts": QUOTA_MAX_ATTEMPTS,
                    "refresh_week": [dict(r) for r in self.db.execute("SELECT * FROM meta")],
                    "refresh_schedule": refresh_schedule(now),
                    "monthly_actual": self.monthly_actual(current),
                    "monthly_unsettled": [month for month in months if not self.monthly_actual(month)["finalized"]],
                    "accounts": accounts,
                    "bindings": [dict(r) for r in self.db.execute("SELECT * FROM bindings")],
                    "in_flight": self.db.execute("SELECT COUNT(*) FROM requests WHERE outcome='in_flight'").fetchone()[0],
                    "recent_switches": [dict(r) for r in self.db.execute("SELECT * FROM switches ORDER BY at DESC LIMIT 10")]}

    def monthly_actual(self, month):
        with self.lock:
            snapshots = [dict(r) for r in self.db.execute(
                "SELECT * FROM snapshots WHERE billing_month=? ORDER BY checked,id", (month,))]
            members = [r[0] for r in self.db.execute("SELECT account FROM monthly_members WHERE month=?", (month,))]
            if month == dt.datetime.fromtimestamp(self.clock()).strftime("%Y-%m"):
                members = set(members) | self.ids
            accounts = {r["id"]: dict(r) for r in self.db.execute("SELECT * FROM accounts")}
            return monthly_report(month, snapshots, members, accounts, self.config.currency, self.clock(), refresh_boundary(self.clock()))

    def report(self, period="all", month=None):
        with self.lock:
            if month is not None:
                return {"monthly_actual": self.monthly_actual(month)}
            rows = [dict(r) for r in self.db.execute("SELECT * FROM requests ORDER BY started")]
            samples = [dict(r) for r in self.db.execute("SELECT * FROM calibration_samples ORDER BY end")]
            for sample in samples:
                sample["risk"] = risk_level(sample["anomalies"], sample["requests"])
            budget = budget_report(rows, samples, self.config.prices, self.config.currency, self.clock(), period)
            groups = {}
            for row in rows:
                if row["started"] < budget["period_start"]:
                    continue
                key = (row["account"], row["model"], dt.datetime.fromtimestamp(row["started"]).date().isoformat())
                group = groups.setdefault(key, {"account": key[0], "model": key[1], "day": key[2],
                    "requests": 0, "input_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0,
                    "reasoning_tokens": 0, "unknown_usage": 0, "unknown_actual_cost": 0,
                    "actual_cost": Decimal(0), "estimated_cost": Decimal(0), "unknown_estimated_cost": 0,
                    "currency": self.config.currency})
                group["requests"] += 1
                for field in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens"):
                    group[field] += row[field] or 0
                group["unknown_usage"] += int(row["input_tokens"] is None or row["output_tokens"] is None)
                group["unknown_actual_cost"] += int(row["actual_cost"] is None)
                group["unknown_estimated_cost"] += int(row["estimated_cost"] is None)
                group["actual_cost"] += money(row["actual_cost"] or 0)
                group["estimated_cost"] += money(row["estimated_cost"] or 0)
            for group in groups.values():
                for field in ("actual_cost", "estimated_cost"):
                    group[field] = str(group[field])
            return {"by_day_account_model": list(groups.values()),
                    "monthly_actual": self.monthly_actual(dt.datetime.fromtimestamp(self.clock()).strftime("%Y-%m")),
                    "budget": budget,
                    "switches": [dict(r) for r in self.db.execute(
                        "SELECT old_account,new_account,at,reason FROM switches WHERE at>=? ORDER BY at DESC",
                        (budget["period_start"],))],
                    "request_diagnostics": [dict(r) for r in self.db.execute(
                        "SELECT d.*,r.account,r.model,r.outcome,r.started FROM request_diagnostics d "
                        "JOIN requests r ON r.id=d.request_id WHERE r.started>=? ORDER BY r.started",
                        (budget["period_start"],))],
                    "calibration_samples": [s for s in samples if s["end"] >= budget["period_start"]],
                    "account_only_reconciliations": [dict(r) for r in self.db.execute(
                        "SELECT * FROM reconciliations WHERE end>=?", (budget["period_start"],))],
                    "note": "Account balance deltas may include usage outside this gateway; do not add them to request costs."}
