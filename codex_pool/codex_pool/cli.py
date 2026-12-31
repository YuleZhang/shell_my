"""Command line entry points; credentials stay in files or child environment."""

import argparse
import datetime as dt
import http.client
import json
import os
import re
import shutil
import sys
import tempfile
from collections import Counter
from decimal import Decimal
from pathlib import Path

from .config import Config, PoolError, default_config, outside_checkout, private_read
from .gateway import local_token, serve
from .report import render_monthly_actual, render_report


def report_month(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
        raise argparse.ArgumentTypeError("month must be YYYY-MM")
    year, month = (int(part) for part in value.split("-"))
    try:
        dt.date(year, month, 1)
    except ValueError:
        raise argparse.ArgumentTypeError("month must be a valid YYYY-MM") from None
    return value


def request_local(config, endpoint, method="GET"):
    token = private_read(config.state_dir / "gateway.key").strip()
    connection = http.client.HTTPConnection("127.0.0.1", config.port, timeout=10)
    try:
        connection.request(method, endpoint, headers={"Authorization": "Bearer " + token})
        response = connection.getresponse()
        if response.status not in (200, 202):
            raise PoolError("Gateway refused the request")
        return json.loads(response.read())
    except (OSError, ValueError, http.client.HTTPException):
        raise PoolError("Cannot contact the local gateway; start codex-pool serve") from None
    finally:
        connection.close()


def install_profile(config):
    config.prepare_state()
    token = local_token(config)
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
    target = outside_checkout(home / "pool.config.toml")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    content = '\n'.join([
        'model_provider = "codex_pool"',
        'model = ' + json.dumps(config.model),
        'model_reasoning_effort = "medium"',
        '',
        '[model_providers.codex_pool]',
        'name = "Local account pool"',
        'base_url = ' + json.dumps(config.local_url + "/v1"),
        'experimental_bearer_token = ' + json.dumps(token),
        'wire_api = "responses"',
        'requires_openai_auth = false',
        'supports_websockets = false',
        'request_max_retries = 0',
        'stream_max_retries = 0',
        '',
    ])
    if target.exists():
        if private_read(target) == content:
            return target
        raise PoolError("pool.config.toml already exists with different settings; it was not overwritten")
    fd, temporary = tempfile.mkstemp(prefix=".pool-profile-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        # Publish the complete private file without overwriting a concurrent edit.
        os.link(temporary, target)
    finally:
        os.unlink(temporary)
    return target


def render_status(data, color=False, width=110, unicode=True):
    def paint(value, code):
        return "\033[%sm%s\033[0m" % (code, value) if color else value

    def bar(fraction, size):
        filled = int(max(0, min(1, fraction)) * size)
        full, empty = ("━", "─") if unicode else ("#", "-")
        return full * filled + empty * (size - filled)

    def timestamp(value):
        if value is None:
            return "unknown"
        try:
            return dt.datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, OverflowError, OSError):
            return "unknown"

    def safe(value):
        return "".join(c if c.isprintable() else " " for c in str(value))

    accounts = data["accounts"]
    maximum = data.get("refresh_max_attempts", 21)
    complete = sum(a.get("refresh_complete", 0) for a in accounts)
    failed = sum(not a.get("refresh_complete", 0) and a.get("refresh_attempts", 0) >= maximum for a in accounts)
    quota_errors = sum(bool(a.get("quota_error")) or bool(a.get("error_kind")) for a in accounts)
    running = data.get("refresh_in_progress", False)
    stale_count = sum(bool(a.get("stale")) for a in accounts)
    state = "REFRESHING" if running else ("INCOMPLETE" if complete < len(accounts) or quota_errors or stale_count else "COMPLETE")
    bound = Counter(b["account"] for b in data["bindings"])
    lines = [paint("CODEX POOL  /  cached quota  /  " + data["currency"], "1"),
             "Refresh  [%s] %d/%d  %s%s" % (
                 bar(complete / max(1, len(accounts)), 20), complete, len(accounts), state,
                 "  |  %d quota errors" % quota_errors if quota_errors else
                 ("  |  %d failed (retry limit)" % failed if failed else "")),
             "Sessions %d  |  In flight %d  |  Timezone %s" % (
                 len(data["bindings"]), data["in_flight"], data["timezone"])]
    schedule = data.get("refresh_schedule") or {}
    if schedule:
        lines.append("Refresh schedule: %s | %s | next %s" % (
            timestamp(schedule.get("cycle")), safe(schedule.get("reason", "unknown")),
            timestamp(schedule.get("next_due")) if isinstance(schedule.get("next_due"), (int, float))
            else safe(schedule.get("next_due", "unknown"))))
    for priority, title in (("normal", "NORMAL"), ("low", "RESERVE / last used")):
        rows = sorted((a for a in accounts if a["priority"] == priority),
                      key=lambda a: (a["remaining"] is None, -Decimal(a["remaining"] or "0"), a["id"]))
        if not rows:
            continue
        known = [a for a in rows if a["remaining"] is not None]
        remaining = sum((Decimal(a["remaining"]) for a in known), Decimal(0))
        lines.extend(["", paint("%s  (%d)  |  known remaining %s %s" % (
            title, len(rows), format(remaining, ",.2f"), data["currency"]), "1")])
        for a in rows:
            attempts = a.get("refresh_attempts", 0)
            error_kinds = {"quota_query_failed": "QUOTA QUERY FAILED",
                           "invalid_quota_snapshot": "INVALID SNAPSHOT",
                           "period_not_rolled_over": "PERIOD NOT ROLLED OVER"}
            if a["quota_error"] or a.get("error_kind"):
                label = ("RETRY" if running and attempts < maximum else "FAILED") + " %d/%d" % (attempts, maximum)
                if a["remaining"] is not None or a.get("stale"):
                    label += " STALE"
                if a.get("error_kind"):
                    label += " " + error_kinds.get(a["error_kind"], "ERROR")
            elif running and not a.get("refresh_complete", 0):
                label = "QUERY %d/%d" % (attempts, maximum)
            else:
                label = "EXHAUSTED" if a["exhausted"] else ("READY" if a["remaining"] is not None else "UNKNOWN")
                if a.get("stale"):
                    label += " STALE"
            if a.get("monthly_error"):
                label += " MONTHLY PERIOD UNKNOWN"
            if a["remaining"] is None:
                gauge, percentage, amount, code = "?" * 16, "   ?  ", "unknown", "33"
            else:
                total, left = Decimal(a["total"]), Decimal(a["remaining"])
                ratio = float(left / total) if total else 0
                gauge, percentage = bar(ratio, 16), "%5.1f%%" % (ratio * 100)
                amount = "%s / %s" % (format(left, ",.2f"), format(total, ",.2f"))
                code = "31" if a["exhausted"] else ("33" if a["quota_error"] or ratio < .2 else "32")
            alias = a["id"] if len(a["id"]) <= 20 else a["id"][:17] + "..."
            row = "  %-20s [%s] %s" % (alias, paint(gauge, code), percentage)
            detail = "%s  |  S:%d  %s" % (amount, bound[a["id"]], label)
            detail += "  |  attempt %s  |  snapshot %s" % (
                timestamp(a.get("last_attempt")), timestamp(a.get("checked")))
            if width < 110:
                lines.extend([row, "    " + detail])
            else:
                lines.append(row + "  " + detail)
    checked = [a["checked"] for a in accounts if a.get("checked") is not None]
    lines.extend(["", "Bars: remaining / total; S: bound session families. Unknown is never zero.",
                  "Read-only cached view; no quota queries. Failed/stale accounts do not unlock reserves."])
    if checked:
        lines.append("Snapshots: %s .. %s" % tuple(dt.datetime.fromtimestamp(t).strftime("%m-%d %H:%M")
                                                   for t in (min(checked), max(checked))))
    ledger = data.get("monthly_actual")
    if isinstance(ledger, dict):
        lines.extend(["", render_monthly_actual(ledger)])
    unsettled = data.get("monthly_unsettled") or []
    if unsettled:
        lines.append("Pending settlement months: " + ", ".join(safe(month) for month in unsettled))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Single-host Codex account pool")
    parser.add_argument("--config", default=str(default_config()), help="Private JSON configuration")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="Run the loopback gateway in the foreground")
    status = commands.add_parser("status", help="Show cached quota bars without quota queries")
    status.add_argument("--json", action="store_true", help="Print machine-readable cached status")
    refresh = commands.add_parser("refresh", help="Start one all-account quota refresh in the running gateway")
    refresh.add_argument("--json", action="store_true", help="Print whether a new refresh was started")
    report = commands.add_parser("report", help="Show request estimates or real monthly upstream quota spend")
    selection = report.add_mutually_exclusive_group()
    selection.add_argument("--period", choices=("week", "month", "all"),
                           help="Request estimate period (default: week)")
    selection.add_argument("--month", type=report_month, metavar="YYYY-MM",
                           help="Show only real account-wide upstream quota spend for a month")
    report.add_argument("--json", action="store_true", help="Print the full report data as JSON")
    commands.add_parser("profile", help="Create a private native Codex profile for codex -p pool")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        config = Config(args.config)
        if args.command == "serve":
            serve(config)
        elif args.command == "refresh":
            data = request_local(config, "/pool/refresh", method="POST")
            if args.json:
                print(json.dumps(data))
            else:
                print("Refresh started." if data["started"] else "Refresh already in progress.")
                print("Run codex-pool status to check progress and quota query failures.")
        elif args.command in ("status", "report"):
            endpoint = "/pool/" + args.command
            if args.command == "report":
                endpoint += "?month=" + args.month if args.month else "?period=" + (args.period or "week")
            data = request_local(config, endpoint)
            if args.command == "status" and not args.json:
                print(render_status(data, color=sys.stdout.isatty() and "NO_COLOR" not in os.environ,
                                    width=shutil.get_terminal_size((110, 24)).columns,
                                    unicode="utf" in (sys.stdout.encoding or "").lower()))
            elif args.command == "report" and not args.json:
                print(render_report(data))
            else:
                print(json.dumps(data, indent=2))
        else:
            print("Native Codex profile ready: %s" % install_profile(config))
        return 0
    except PoolError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError):
        print("Pool operation failed; check private configuration and local service state", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
