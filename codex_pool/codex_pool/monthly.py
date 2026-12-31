"""Calendar-month account spending from upstream snapshots only."""

import datetime as dt
import re
from decimal import Decimal


def valid_month(value):
    return (isinstance(value, str) and re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value)
            is not None and value[:4] != "0000")


def period_month(period):
    value = period.rsplit(":", 1)[-1] if isinstance(period, str) else None
    return value if valid_month(value) else None


def monthly_report(month, snapshots, members, accounts, currency, now, boundary):
    if not valid_month(month) or month > dt.datetime.fromtimestamp(now).strftime("%Y-%m"):
        raise ValueError("Invalid report month")
    current = month == dt.datetime.fromtimestamp(now).strftime("%Y-%m")
    latest = {}
    for row in snapshots:
        if row["billing_month"] != month or row["currency"] != currency:
            continue
        key = (row["account"], row["period"])
        previous = latest.get(key)
        if previous and previous["finalized"] and not row["finalized"]:
            continue
        latest[key] = row
    expected = set(members) | {key[0] for key in latest}
    missing, stale, unsettled, rows = [], [], [], []
    for account in sorted(expected):
        records = [r for (alias, _), r in latest.items() if alias == account]
        state = accounts.get(account, {})
        checked = min((r["checked"] for r in records), default=None)
        failed = bool(state.get("quota_error")) if current else False
        finalized = bool(records) and all(r["finalized"] for r in records)
        if not records:
            missing.append(account)
        elif current and (checked < boundary or failed):
            stale.append(account)
        if not current and not finalized:
            unsettled.append(account)
        rows.append({"account": account,
                     "used": str(sum((Decimal(r["used"]) for r in records), Decimal(0))) if records else None,
                     "checked": checked, "finalized": finalized, "quota_error": failed,
                     "periods": sorted(r["period"] for r in records)})
    known = [r for r in rows if r["used"] is not None]
    complete = bool(expected) and not missing and not stale
    return {"month": month, "currency": currency, "as_of": now,
            "confirmed_total": str(sum((Decimal(r["used"]) for r in known), Decimal(0))) if known else None,
            "expected_accounts": len(expected), "known_accounts": len(known),
            "missing_accounts": missing, "stale_accounts": stale, "unsettled_accounts": unsettled,
            "complete": complete, "finalized": complete and not current and not unsettled,
            "accounts": rows,
            "scope": "所有已记录账户（含网关外消费），按上游账期累计用量汇总"}
