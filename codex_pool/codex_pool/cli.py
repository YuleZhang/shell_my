"""Command line entry points; credentials stay in files or child environment."""

import argparse
import datetime as dt
import http.client
import json
import os
import shutil
import sys
import tempfile
from collections import Counter
from decimal import Decimal
from pathlib import Path

from .config import Config, PoolError, default_config, outside_checkout, private_read
from .gateway import local_token, serve
from .report import render_report


def request_local(config, endpoint):
    token = private_read(config.state_dir / "gateway.key").strip()
    connection = http.client.HTTPConnection("127.0.0.1", config.port, timeout=10)
    try:
        connection.request("GET", endpoint, headers={"Authorization": "Bearer " + token})
        response = connection.getresponse()
        if response.status != 200:
            raise PoolError("Gateway refused the status request")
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

    accounts = data["accounts"]
    maximum = data.get("refresh_max_attempts", 21)
    complete = sum(a.get("refresh_complete", 0) for a in accounts)
    failed = sum(not a.get("refresh_complete", 0) and a.get("refresh_attempts", 0) >= maximum for a in accounts)
    running = data["refresh_in_progress"]
    state = "REFRESHING" if running else ("INCOMPLETE" if complete < len(accounts) else "COMPLETE")
    bound = Counter(b["account"] for b in data["bindings"])
    lines = [paint("CODEX POOL  /  cached quota  /  " + data["currency"], "1"),
             "Refresh  [%s] %d/%d  %s%s" % (
                 bar(complete / max(1, len(accounts)), 20), complete, len(accounts), state,
                 "  |  %d failed (retry limit)" % failed if failed else ""),
             "Sessions %d  |  In flight %d  |  Timezone %s" % (
                 len(data["bindings"]), data["in_flight"], data["timezone"])]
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
            if a["quota_error"]:
                label = ("RETRY" if running and attempts < maximum else "FAILED") + " %d/%d" % (attempts, maximum)
                if a["remaining"] is not None:
                    label += " STALE"
            elif running and not a.get("refresh_complete", 0):
                label = "QUERY %d/%d" % (attempts, maximum)
            else:
                label = "EXHAUSTED" if a["exhausted"] else ("READY" if a["remaining"] is not None else "UNKNOWN")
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
            if width < 110:
                lines.extend([row, "    " + detail])
            else:
                lines.append(row + "  " + detail)
    checked = [a["checked"] for a in accounts if a["checked"] is not None]
    lines.extend(["", "Bars: remaining / total; S: bound session families. Unknown is never zero.",
                  "Read-only cached view; no quota queries. Failed/stale accounts do not unlock reserves."])
    if checked:
        lines.append("Snapshots: %s .. %s" % tuple(dt.datetime.fromtimestamp(t).strftime("%m-%d %H:%M")
                                                   for t in (min(checked), max(checked))))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Single-host Codex account pool")
    parser.add_argument("--config", default=str(default_config()), help="Private JSON configuration")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="Run the loopback gateway in the foreground")
    status = commands.add_parser("status", help="Show cached quota bars without quota queries")
    status.add_argument("--json", action="store_true", help="Print machine-readable cached status")
    report = commands.add_parser("report", help="Show model token usage, calibrated costs, and budgets")
    report.add_argument("--period", choices=("week", "month", "all"), default="week")
    report.add_argument("--json", action="store_true", help="Print the full ledger and budget data as JSON")
    commands.add_parser("profile", help="Create a private native Codex profile for codex -p pool")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        config = Config(args.config)
        if args.command == "serve":
            serve(config)
        elif args.command in ("status", "report"):
            endpoint = "/pool/" + args.command
            if args.command == "report":
                endpoint += "?period=" + args.period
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
