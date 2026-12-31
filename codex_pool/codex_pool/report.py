"""Local token summaries and explicitly hypothetical model budgets."""

import calendar
import datetime as dt
import unicodedata
from collections import Counter
from decimal import Decimal


def _safe_label(value, limit=80):
    text = "".join(c if c.isprintable() else " " for c in str(value))
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _timestamp(value):
    if value is None:
        return "unknown"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return dt.datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OverflowError, OSError):
            return "unknown"
    return _safe_label(value)


def _actual_amount(value):
    if value is None:
        return "—"
    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            return "—"
    except ArithmeticError:
        return "—"
    return format(amount, ",.4f")


def render_monthly_actual(ledger, summary=False):
    month = _safe_label(ledger.get("month", "unknown"), 7)
    currency = _safe_label(ledger.get("currency", "unknown"), 12)
    expected = ledger.get("expected_accounts")
    known = ledger.get("known_accounts")
    missing = ledger.get("missing_accounts") or []
    stale = set(ledger.get("stale_accounts") or [])
    unsettled = set(ledger.get("unsettled_accounts") or [])
    complete = bool(ledger.get("complete"))
    finalized = bool(ledger.get("finalized"))
    as_of = _timestamp(ledger.get("as_of"))
    accounts = ledger.get("accounts") or []
    settled = (complete and finalized and ledger.get("confirmed_total") is not None
               and known == expected and not missing and not stale and not unsettled
               and all(account.get("finalized") and not account.get("quota_error") for account in accounts))

    lines = ["2. 账户月度真实上游额度消费（%s · %s）" % (month, currency),
             "范围：%s；金额为上游额度累计用量观察，不是按请求估算的费用。" %
             _safe_label(ledger.get("scope", "unknown"))]
    if settled:
        lines.append("月度已结算总额：%s %s" % (_actual_amount(ledger.get("confirmed_total")), currency))
    elif ledger.get("confirmed_total") is None:
        lines.append("已观察部分合计：— %s（未知，不是 0）" % currency)
    else:
        lines.append("已观察部分合计：%s %s（不是完整月度总额）" %
                     (_actual_amount(ledger.get("confirmed_total")), currency))
    lines.append("账户覆盖：%s/%s · 报表时间 %s" % (
        "未知" if known is None else _safe_label(known),
        "未知" if expected is None else _safe_label(expected), as_of))
    checked = [a["checked"] for a in accounts if a.get("checked") is not None]
    if checked:
        lines.append("额度采集时间：%s ～ %s" % (_timestamp(min(checked)), _timestamp(max(checked))))

    states = []
    if not complete or missing:
        states.append("覆盖不完整")
    if stale:
        states.append("含过期快照")
    if unsettled:
        states.append("等待上游结算")
    if not finalized:
        try:
            observed = dt.datetime.fromtimestamp(ledger["as_of"]).strftime("%Y-%m")
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            observed = str(ledger.get("as_of", ""))[:7]
        states.append("当前月未最终结算" if month >= observed else "历史月待结算")
    if not settled:
        lines.append("状态：" + " · ".join(states or ["未最终结算"]))
    else:
        lines.append("状态：已最终结算")
    if summary:
        return "\n".join(lines)

    for title, aliases in (("缺失账户", missing), ("过期账户", ledger.get("stale_accounts") or []),
                           ("待结算账户", ledger.get("unsettled_accounts") or [])):
        if aliases:
            lines.append("%s：%s" % (title, ", ".join(_safe_label(a) for a in aliases)))

    if accounts:
        lines.append("账户明细：")
        for account in accounts:
            alias = _safe_label(account.get("account", "unknown"))
            used = _actual_amount(account.get("used"))
            status = []
            if account.get("quota_error"):
                status.append("额度查询失败")
            if alias in stale:
                status.append("快照过期")
            if alias in unsettled:
                status.append("待结算")
            if not account.get("finalized"):
                status.append("未最终结算")
            if not status:
                status.append("已确认")
            periods = ", ".join(_safe_label(p, 40) for p in account.get("periods") or []) or "未知"
            lines.append("  %s  %s %s | 快照 %s | 周期 %s | %s" % (
                alias, used, currency, _timestamp(account.get("checked")), periods, " · ".join(status)))
    else:
        lines.append("账户明细：未知")
    lines.append("实际金额来自上游额度快照；缺少最终结算证据时保持待结算，未知不会按 0 处理。")
    return "\n".join(lines)


def risk_level(anomalies, requests):
    if not requests:
        return None
    return "low" if anomalies * 10 < requests else "high"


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
    completed = [r for r in selected if r["outcome"] in ("completed", "response.completed")]
    failures = Counter(r["outcome"] for r in selected if r["outcome"] not in
                       ("completed", "response.completed", "in_flight"))
    observed_start = min((r["started"] for r in completed), default=now)
    days = Decimal(str(max(0, now - observed_start))) / 86400
    calibrated = {}
    for sample in samples:
        if (sample["status"] != "accepted" or sample["currency"] != currency
                or sample["end"] < now - 30 * 86400 or sample["end"] > now):
            continue
        group = calibrated.setdefault(sample["model"], {"amount": Decimal(0), "tokens": 0,
            "input": 0, "cached": 0, "write": 0, "output": 0, "windows": 0, "requests": 0, "anomalies": 0,
            "start": sample["start"], "end": sample["end"], "sample_ids": []})
        group["amount"] += Decimal(sample["amount"])
        group["input"] += sample["input_tokens"]
        group["cached"] += sample["cached_tokens"]
        group["write"] += sample.get("cache_write_tokens", 0)
        group["output"] += sample["output_tokens"]
        group["tokens"] += sample["input_tokens"] + sample["output_tokens"]
        group["anomalies"] += sample.get("anomalies", 0)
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
                "risk": risk_level(sample["anomalies"], sample["requests"]),
                "anomalies": sample["anomalies"],
                "cache_hit_rate": sample["cached"] / sample["input"] if sample["input"] else None,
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
    for row in completed:
        group = groups.setdefault(row["model"], {"model": row["model"], "requests": 0,
            "input_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "unknown_usage": 0,
            "actual_cost": Decimal(0), "actual_known_requests": 0,
            "estimated_cost": Decimal(0), "estimated_known_requests": 0,
            "efforts": Counter(), "cache_input": 0, "pricing": price_info(row["model"])})
        group["requests"] += 1
        group["efforts"][row.get("effort") or "unknown"] += 1
        if row["cached_tokens"] is not None:
            group["cache_input"] += row["input_tokens"] or 0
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
        cache_input = group["cache_input"]
        group["cache_hit_rate"] = group["cached_tokens"] / cache_input if cache_input else None
        for field, count in (("actual_cost", "actual_known_requests"), ("estimated_cost", "estimated_known_requests")):
            group[field] = str(group[field]) if group[count] else None

    inp = sum(r["input_tokens"] for r in valid)
    cached = sum(r["cached_tokens"] for r in valid)
    out = sum(r["output_tokens"] for r in valid)
    written = sum(r["cache_write_tokens"] for r in valid)
    cache_input = sum(group.pop("cache_input") for group in groups.values())
    cache_read = sum(group["cached_tokens"] for group in groups.values())
    comparisons = []
    for model in sorted(set(groups) | set(prices) | set(calibrated)):
        cost = estimate(model, inp, cached, out, written) if valid else None
        comparisons.append({"model": model, "pricing": price_info(model),
            "observed_workload_cost": str(cost) if cost is not None else None,
            "weekly_cost": str(cost / days * 7) if cost is not None and days > 0 else None,
            "monthly_cost": str(cost / days * calendar.monthrange(today.year, today.month)[1])
                if cost is not None and days > 0 else None})
    return {"currency": currency, "period": period, "period_start": start, "as_of": now,
            "provisional": 0 < days < 1, "observed_start": observed_start, "observed_days": str(days),
            "models": sorted(groups.values(), key=lambda g: -(g["input_tokens"] + g["output_tokens"])),
            "workload": {"requests": len(selected), "successful_requests": len(completed),
                         "failed_requests": sum(failures.values()),
                         "in_flight": len(selected) - len(completed) - sum(failures.values()),
                         "priceable_requests": len(valid),
                         "cache_hit_rate": cache_read / cache_input if cache_input else None,
                         "excluded_requests": len(selected) - len(valid),
                         "input_tokens": inp, "cached_tokens": cached, "cache_write_tokens": written, "output_tokens": out},
            "comparisons": comparisons,
            "failure_reasons": dict(failures),
            "assumptions": ["Estimated costs revalue known usage at current configured rates or calibration from the last 30 days; historical ledger charges are unchanged.",
                "Calibration is an aggregate balance delta, not a per-request actual charge. Its blended rate assumes the sample's input/cache-read/cache-write/output mix; billing lag can bias it.",
                "Forecasts assume the same daily token volume, including inactive calendar days, and are provisional below 24 hours.",
                "Model comparisons do not predict changes in output length, cache hits, or reasoning effort. Unknown usage is excluded."]}


def render_report(data):
    if "budget" not in data:
        ledger = data.get("monthly_actual")
        if not isinstance(ledger, dict):
            return "Monthly upstream quota actual: unknown"
        return render_monthly_actual(ledger)
    budget = data["budget"]
    models = budget["models"]
    currency = budget["currency"]

    def cells(value):
        return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1
                   for c in value)

    def label(value, limit=24):
        value = "".join(c if c.isprintable() else " " for c in str(value))
        if cells(value) <= limit:
            return value
        while cells(value) > limit - 1:
            value = value[:-1]
        return value + "…"

    def table(headers, rows, numeric=()):
        values = [headers] + [[str(v) for v in row] for row in rows]
        widths = [max(cells(row[i]) for row in values) for i in range(len(headers))]

        def border(left, middle, right):
            return left + middle.join("─" * (n + 2) for n in widths) + right

        def row_line(row):
            parts = []
            for i, value in enumerate(row):
                pad = " " * (widths[i] - cells(value))
                parts.append(" " + (pad + value if i in numeric else value + pad) + " ")
            return "│" + "│".join(parts) + "│"

        return "\n".join([border("┌", "┬", "┐"), row_line(headers), border("├", "┼", "┤"),
                          *(row_line(row) for row in values[1:]), border("└", "┴", "┘")])

    def tokens(value):
        for scale, suffix in ((10**9, "B"), (10**6, "M"), (10**3, "K")):
            if value >= scale:
                return ("%.2f" % (value / scale)).rstrip("0").rstrip(".") + suffix
        return str(value)

    def money_cell(value, covered=None, count=None):
        if value is None:
            return "—"
        amount = Decimal(value)
        text = "<0.0001" if 0 < amount < Decimal("0.0001") else format(amount, ",.4f")
        return text + ("*" if covered is not None and covered < count else "")

    period = {"week": "本周", "month": "本月", "all": "全部"}[budget["period"]]
    days = Decimal(budget["observed_days"])
    observed = "%.1f 小时" % (days * 24) if days < 1 else "%.1f 天" % days
    total = sum(r["input_tokens"] + r["output_tokens"] for r in models)
    workload = budget["workload"]
    requests = workload["successful_requests"]
    lines = ["CODEX POOL · %s · %s · 观测 %s" % (period, currency, observed),
             "全部请求 %d · 成功 %d · 异常 %d · 进行中 %d · 成功请求用量完整 %d/%d" %
             (workload["requests"], requests, workload["failed_requests"], workload["in_flight"],
              workload["priceable_requests"], requests),
             "", "1. 当前期间 Token 实况、费用估算与预测（全池成功请求，%s）" % currency]

    def percent(rate):
        return "—" if rate is None else "%.2f%%" % (100 * rate)

    usage = []
    for row in models:
        efforts = "/".join("未记录" if k == "unknown" else k for k in sorted(row["efforts"]))
        usage.append([label(row["model"]), efforts, row["requests"],
            *(tokens(row[k]) if row["unknown_usage"] < row["requests"] else "—"
              for k in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens")),
            tokens(row["input_tokens"] + row["output_tokens"]) if row["unknown_usage"] < row["requests"] else "—",
            percent(row["cache_hit_rate"]),
            money_cell(row["actual_cost"], row["actual_known_requests"], row["requests"]),
            money_cell(row["estimated_cost"], row["estimated_known_requests"], row["requests"])])
    if models:
        totals = ["合计", "", requests, *(tokens(sum(r[k] for r in models))
                    for k in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens"))]
        totals.extend([tokens(total), percent(workload["cache_hit_rate"])])
        for field, count in (("actual_cost", "actual_known_requests"), ("estimated_cost", "estimated_known_requests")):
            covered = sum(r[count] for r in models)
            value = sum((Decimal(r[field] or "0") for r in models), Decimal(0)) if covered else None
            totals.append(money_cell(value, covered, requests))
        usage.append(totals)
        lines.append(table(["模型", "Effort", "成功", "输入", "缓存读", "缓存写", "输出", "总 token", "缓存命中率", "实扣", "本期估算"], usage, range(2, 11)))
    else:
        lines.append(table(["状态"], [["本期暂无成功请求" if workload["requests"] else "本期暂无请求"]]))

    priced = [r for r in budget["comparisons"] if r["pricing"]["source"] != "unknown"]
    calibration = []
    for row in priced:
        info = row["pricing"]
        if info["source"] != "balance_calibration":
            continue
        risk = "低风险" if info["risk"] == "low" else "高风险"
        anomaly = "%d/%d (%s)" % (info["anomalies"], info["requests"],
                                 percent(info["anomalies"] / info["requests"]))
        calibration.append([label(row["model"]), tokens(info["input_tokens"] + info["output_tokens"]),
                            percent(info["cache_hit_rate"]), money_cell(info["amount"]), anomaly, risk])
    if calibration:
        lines.extend(["", "余额校准样本（近 30 天，%s，已计入对应期间用量）" % currency,
                      table(["模型", "样本用量", "缓存命中率", "消费增量", "异常请求", "风险"],
                            calibration, (1, 2, 3, 4)),
                      "异常率低于 10% 为低风险。402/403/502 和额度耗尽拒绝已排除，网关外消费可能抬高单价。"])
    lines.extend(["", "1.3 费用估算与预测（相同 token 用量，%s；不是账户真实月度消费）" % currency])
    if priced:
        rows = []
        for row in sorted(priced, key=lambda r: (r["observed_workload_cost"] is None,
                          Decimal(r["observed_workload_cost"] or "0"), r["model"])):
            info = row["pricing"]
            source = ("校准 %d窗/%d请求" % (info["samples"], info["requests"])) if info["source"] == "balance_calibration" else "配置单价"
            unit = money_cell(info["blended_per_million"]) if info["source"] == "balance_calibration" else "分项计价"
            rows.append([label(row["model"]), unit, money_cell(row["observed_workload_cost"]),
                         money_cell(row["weekly_cost"]), money_cell(row["monthly_cost"]), source])
        headers = ["模型", "综合/百万token", "本期折算", "预计每周", "预计每月", "价格依据"]
        if len(models) == len(priced) == 1 and models[0]["model"] == priced[0]["model"]:
            headers.pop(2)
            rows[0].pop(2)
        lines.append(table(headers, rows, range(1, len(headers) - 1)))
    else:
        lines.append(table(["状态", "原因"], [["暂不能估算", "尚无可用单价或有效 CNY 校准样本" if currency == "CNY"
                                             else "尚无可用单价或有效校准样本"]]))
    notices = []
    unknown = sum(r["pricing"]["source"] == "unknown" for r in budget["comparisons"])
    if priced and unknown:
        notices.append("另有 %d 个模型缺少价格，未参与对比" % unknown)
    if budget["provisional"] and any(r["weekly_cost"] is not None for r in priced):
        notices.append("观测不足 24 小时，周/月为临时预测，按当前用量速率外推")
    excluded = requests - workload["priceable_requests"]
    if excluded:
        notices.append("%d 条请求用量不完整，未纳入预算" % excluded)
    rejected = sum(s["status"] != "accepted" for s in data["calibration_samples"])
    if rejected:
        notices.append("%d 个校准窗口未通过校验" % rejected)
    if notices:
        lines.append("提示：" + "；".join(notices) + "。")
    reasons = budget.get("failure_reasons", {})
    switches = data.get("switches", [])
    lines.extend(["", "额度耗尽拒绝 %d 次，账户切换 %d 次" %
                  (reasons.get("balance_exhausted", 0), len(switches))])
    if switches:
        lines.append(table(["最近切换（最多 10 条）", "原账户", "新账户"],
            [[dt.datetime.fromtimestamp(r["at"]).strftime("%Y-%m-%d %H:%M:%S"),
              label(r["old_account"]), label(r["new_account"])] for r in switches[:10]]))
    if reasons:
        names = {"interrupted": "历史中断（未记录断开位置）", "client_disconnected": "客户端连接断开",
                 "upstream_timeout": "上游超时", "upstream_transport_error": "上游传输错误",
                 "gateway_error": "网关处理错误", "stream_incomplete": "上游缺少结束事件",
                 "balance_exhausted": "额度耗尽拒绝", "response.failed": "上游生成失败",
                 "response.incomplete": "上游生成不完整"}
        lines.extend(["", "未完成请求分类", table(["原因", "请求"],
            [[names.get(reason, "上游 HTTP " + reason[len("upstream_rejected_"):] if reason.startswith("upstream_rejected_")
                        else label(reason)), count] for reason, count in sorted(reasons.items(), key=lambda r: -r[1])], (1,))])
    lines.extend(["", "1.4 事实与估算：请求实扣仅来自响应明示金额；请求费用折算、周/月预测均为估算。",
                  "— 表示未知，不是 0；* 表示部分费用。输入已包含缓存读/写，勿重复相加。",
                  "K/M/B 为千/百万/十亿 token。预算受缓存比例、计费延迟和日均用量影响。",
                  "完整数值、覆盖率与校准明细：codex-pool report --period %s --json（只读，不查询额度）。" % budget["period"]])
    if isinstance(data.get("monthly_actual"), dict):
        lines.extend(["", render_monthly_actual(data["monthly_actual"])])
    return "\n".join(lines)
