"""Local token summaries and explicitly hypothetical model budgets."""

import calendar
import datetime as dt
from decimal import Decimal


def budget_report(rows, samples, prices, currency, now, period):
    today = dt.datetime.fromtimestamp(now)
    midnight = today.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        start = (midnight - dt.timedelta(days=today.weekday())).timestamp()
    elif period == "month":
        start = midnight.replace(day=1).timestamp()
    elif period == "all":
        start = 0
    else:
        raise ValueError("Unknown report period")
    selected = [r for r in rows if start <= r["started"] <= now]
    observed_start = min((r["started"] for r in selected), default=now)
    days = Decimal(str(max(0, now - observed_start))) / 86400
    calibrated = {}
    for sample in samples:
        if (sample["status"] != "accepted" or sample["currency"] != currency
                or sample["end"] < now - 30 * 86400 or sample["end"] > now):
            continue
        group = calibrated.setdefault(sample["model"], {"amount": Decimal(0), "tokens": 0,
            "input": 0, "cached": 0, "write": 0, "output": 0, "windows": 0, "requests": 0,
            "start": sample["start"], "end": sample["end"], "sample_ids": []})
        group["amount"] += Decimal(sample["amount"])
        group["input"] += sample["input_tokens"]
        group["cached"] += sample["cached_tokens"]
        group["write"] += sample.get("cache_write_tokens", 0)
        group["output"] += sample["output_tokens"]
        group["tokens"] += sample["input_tokens"] + sample["output_tokens"]
        group["windows"] += 1
        group["requests"] += sample["requests"]
        group["start"] = min(group["start"], sample["start"])
        group["end"] = max(group["end"], sample["end"])
        group["sample_ids"].append(sample["id"])

    def price_info(model):
        if model in prices:
            return {"source": "configured_rates", "per_million": {k: str(v) for k, v in prices[model].items()}}
        sample = calibrated.get(model)
        if sample and sample["tokens"] and sample["amount"] > 0:
            return {"source": "balance_calibration", "blended_per_million": str(
                sample["amount"] * 1000000 / sample["tokens"]),
                "samples": sample["windows"], "requests": sample["requests"],
                "sample_ids": sample["sample_ids"], "start": sample["start"], "end": sample["end"],
                "input_tokens": sample["input"], "cached_tokens": sample["cached"],
                "cache_write_tokens": sample["write"],
                "output_tokens": sample["output"], "amount": str(sample["amount"])}
        return {"source": "unknown"}

    def estimate(model, inp, cached, out, written):
        info = price_info(model)
        if info["source"] == "configured_rates":
            if written:
                return None  # Cache-write tariffs require provider-specific verification.
            rate = info["per_million"]
            return (Decimal(str(rate["input"])) * (inp - cached)
                    + Decimal(str(rate["cached_input"])) * cached
                    + Decimal(str(rate["output"])) * out) / 1000000
        if info["source"] == "balance_calibration":
            return Decimal(info["blended_per_million"]) * (inp + out) / 1000000
        return None

    groups = {}
    valid = []
    for row in selected:
        group = groups.setdefault(row["model"], {"model": row["model"], "requests": 0,
            "input_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "unknown_usage": 0,
            "actual_cost": Decimal(0), "actual_known_requests": 0,
            "estimated_cost": Decimal(0), "estimated_known_requests": 0,
            "failed_requests": 0, "in_flight": 0, "pricing": price_info(row["model"])})
        group["requests"] += 1
        group["in_flight"] += int(row["outcome"] == "in_flight")
        group["failed_requests"] += int(row["outcome"] not in ("in_flight", "completed", "response.completed"))
        known = row["input_tokens"] is not None and row["output_tokens"] is not None
        group["unknown_usage"] += int(not known)
        for field in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens"):
            group[field] += row[field] or 0
        if row["actual_cost"] is not None:
            group["actual_cost"] += Decimal(row["actual_cost"])
            group["actual_known_requests"] += 1
        if known and row["cached_tokens"] is not None and row["cache_write_tokens"] is not None:
            valid.append(row)
            cost = estimate(row["model"], row["input_tokens"], row["cached_tokens"], row["output_tokens"], row["cache_write_tokens"])
            if cost is not None:
                group["estimated_cost"] += cost
                group["estimated_known_requests"] += 1
    for group in groups.values():
        for field, count in (("actual_cost", "actual_known_requests"), ("estimated_cost", "estimated_known_requests")):
            group[field] = str(group[field]) if group[count] else None

    inp = sum(r["input_tokens"] for r in valid)
    cached = sum(r["cached_tokens"] for r in valid)
    out = sum(r["output_tokens"] for r in valid)
    written = sum(r["cache_write_tokens"] for r in valid)
    comparisons = []
    for model in sorted(set(groups) | set(prices) | set(calibrated)):
        cost = estimate(model, inp, cached, out, written) if valid else None
        comparisons.append({"model": model, "pricing": price_info(model),
            "observed_workload_cost": str(cost) if cost is not None else None,
            "weekly_cost": str(cost / days * 7) if cost is not None and days >= 1 else None,
            "monthly_cost": str(cost / days * calendar.monthrange(today.year, today.month)[1])
                if cost is not None and days >= 1 else None})
    return {"currency": currency, "period": period, "period_start": start, "as_of": now,
            "observed_start": observed_start, "observed_days": str(days),
            "models": sorted(groups.values(), key=lambda g: -(g["input_tokens"] + g["output_tokens"])),
            "workload": {"requests": len(selected), "priceable_requests": len(valid),
                         "excluded_requests": len(selected) - len(valid),
                         "input_tokens": inp, "cached_tokens": cached, "cache_write_tokens": written, "output_tokens": out},
            "comparisons": comparisons,
            "assumptions": ["Estimated costs revalue known usage at current configured rates or calibration from the last 30 days; historical ledger charges are unchanged.",
                "Calibration is an aggregate balance delta, not a per-request actual charge. Its blended rate assumes the sample's input/cache-read/cache-write/output mix; billing lag can bias it.",
                "Forecasts assume the same daily token volume, including inactive calendar days, and require at least 24 hours of observations.",
                "Model comparisons do not predict changes in output length, cache hits, or reasoning effort. Unknown usage is excluded."]}


def render_report(data):
    budget = data["budget"]
    currency = budget["currency"]

    def amount(value):
        return "unknown" if value is None else format(Decimal(value), ",.4f")

    def label(value):
        return "".join(c if c.isprintable() else "?" for c in value)[:28]

    lines = ["CODEX POOL / USAGE & BUDGET / " + currency,
             "%s  |  %.2f observed calendar days  |  %d requests, %d excluded from budgets" % (
                 budget["period"].upper(), float(budget["observed_days"]), budget["workload"]["requests"],
                 budget["workload"]["excluded_requests"]), "",
             "MODEL                         INPUT (uncached / cached)       OUTPUT     ACTUAL       ESTIMATE"]
    for row in budget["models"]:
        lines.append("%-28s %12s / %-12s %10s  %11s  %11s" % (label(row["model"]),
            format(row["input_tokens"] - row["cached_tokens"], ","), format(row["cached_tokens"], ","),
            format(row["output_tokens"], ","), amount(row["actual_cost"]), amount(row["estimated_cost"])))
        lines.append("  requests %d | actual coverage %d/%d | estimate coverage %d/%d | failed %d | in flight %d" % (
            row["requests"], row["actual_known_requests"], row["requests"],
            row["estimated_known_requests"], row["requests"], row["failed_requests"], row["in_flight"]))
        lines.append("  cache-write tokens: %s (included in uncached input)" % format(row["cache_write_tokens"], ","))
    lines.append("Known total tokens: %s (input %s, including cached %s; output %s)" % tuple(
        format(n, ",") for n in (
            sum(r["input_tokens"] + r["output_tokens"] for r in budget["models"]),
            sum(r["input_tokens"] for r in budget["models"]),
            sum(r["cached_tokens"] for r in budget["models"]),
            sum(r["output_tokens"] for r in budget["models"]))))
    lines.extend(["", "SAME OBSERVED TOKEN VOLUME / MODEL COMPARISON",
                  "MODEL                           OBSERVED          WEEK         MONTH   PRICE SOURCE"])
    for row in budget["comparisons"]:
        info = row["pricing"]
        lines.append("%-28s %12s  %12s  %12s   %s" % (label(row["model"]), amount(row["observed_workload_cost"]),
            amount(row["weekly_cost"]), amount(row["monthly_cost"]), info["source"]))
        if info["source"] == "balance_calibration":
            lines.append("  %s %s / 1M tokens | %d windows, %d requests | sample tokens input/cache-read/cache-write/output: %s/%s/%s/%s" % (
                amount(info["blended_per_million"]), currency, info["samples"], info["requests"],
                info["input_tokens"], info["cached_tokens"], info["cache_write_tokens"], info["output_tokens"]))
        elif info["source"] == "configured_rates":
            lines.append("  %s / 1M tokens, input/cache/output: %s/%s/%s" % (
                currency, *(info["per_million"][key] for key in ("input", "cached_input", "output"))))
    samples = data["calibration_samples"]
    lines.extend(["", "CALIBRATION / %d accepted windows, %d excluded windows in selected period" % (
        sum(s["status"] == "accepted" for s in samples), sum(s["status"] != "accepted" for s in samples))])
    for sample in samples[-10:]:
        lines.append("  %s / %s | %s %s | %s" % (sample["account"], label(sample["model"] or "mixed/unknown"),
                     amount(sample["amount"]), currency, sample["status"]))
    if not budget["models"]:
        lines.append("No requests in this period.")
    if Decimal(budget["observed_days"]) < 1:
        lines.append("Week/month forecast unavailable: less than 24 hours of observations.")
    lines.extend(["", *budget["assumptions"], "Read-only report; no quota queries. Unknown costs are not zero."])
    return "\n".join(lines)
