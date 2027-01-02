"""Describe the selected archive's coverage without treating missing observations as zero."""

from collections import Counter

from data_provider.board_daily import supports_daily
from src.services.board_prices import history_match, same_source_history_conflicts
from src.services.board_outcome import pool_conflict


SOURCE_NAMES = {"closed": "涨停池", "broken": "炸板池", "themes": "概念成分", "news": "归因与公告"}
GAP_LABELS = {
    "not_listed": "同花顺本次涨停榜未收录该股",
    "label_missing": "同花顺已收录，归因字段为空或无有效标签",
    "source_failed": "同花顺涨停榜请求或校验失败",
    "unverified": "本版未取得可核实的同花顺归因",
}
STATUS_NAMES = {
    "ok": "已采集", "partial": "部分缺失", "unavailable": "不可用", "conflict": "数据冲突",
    "skipped": "未采集", "no_historical_membership": "无历史成分", "unknown": "未记录",
}


def _coverage(run):
    stocks = {s["code"] for s in run["stocks"]}
    members = {m["code"] for t in run["themes"] if t.get("complete")
               and t.get("expected") == len(t["members"]) for m in t["members"]}
    attributed = {i["code"] for i in run["items"] if i["kind"] == "attribution"}
    closed = [s for s in run["stocks"] if s["pool"] == "closed"]
    return {
        "stocks": len(stocks), "theme_matched": len(stocks & members),
        "theme_total": None if run.get("is_backfill") or not members else len(stocks),
        "attributed": sum(s["code"] in attributed for s in closed),
        "closed_total": run.get("closed"),
        "mixed_pool_sources": run["sources"].get("closed", {}).get("source")
        != run["sources"].get("broken", {}).get("source"),
        "pools_verified": all(run.get(k) is not None and run["sources"].get(k, {}).get("status") == "ok"
                              for k in ("closed", "broken"))
        and not any(pool_conflict(s, run.get("trade_date"), run.get("observed_at")) for s in run["stocks"]),
    }


def _diagnostics(run, series, dates):
    closed = {s["code"] for s in run["stocks"] if s["pool"] == "closed"}
    windows, streaks = [], []
    rejections = run["sources"].get("themes", {}).get("quote_rejections", {})
    for theme in run["themes"]:
        codes = {m["code"] for m in theme["members"]}
        if not (codes & closed):
            continue
        gaps = theme.get("quote_gaps")
        complete = theme["complete"] and theme.get("expected") == len(codes)
        windows.append(dict(name=theme.get("name", theme["id"]), count=len(codes),
                            ready=bool(complete and theme.get("return_window")), complete=complete,
                            valid=len(codes) - len(gaps) if gaps is not None else None,
                            failures=dict(Counter(gaps.values())) if gaps else {}, examples=list(gaps or {})[:3]))
        if gaps and rejections:
            windows[-1]["rejection_reasons"] = dict(Counter(rejections.get(code, {}).get("reason", reason)
                                                            for code, reason in gaps.items()))
            windows[-1]["rejection_examples"] = [
                dict(code=code, **rejections[code]) for code in sorted(gaps) if code in rejections][:3]
    for stock in run["stocks"]:
        code = stock["code"]
        if code not in closed or (stock.get("streak") or 0) < 2:
            continue
        bars = {b["date"]: b for b in series.get(code, {}).get("bars", [])}
        previous = bars.get(dates[-2]) if len(dates) >= 2 else None
        anchor = bars.get(dates[-1]) if dates else None
        status = "missing"
        if anchor and previous and anchor.get("source") and previous.get("source"):
            status = "same" if anchor["source"] == previous["source"] else history_match(anchor, previous)
            if status == "same" and same_source_history_conflicts([previous, anchor]):
                status = "conflict"
        streaks.append(dict(code=code, name=stock.get("name"), previous=(previous or {}).get("source"),
                            current=(anchor or {}).get("source"), status=status))
    source = run["sources"].get("themes", {})
    checks = [c for c in source.get("checks", []) if c["status"] != "ok"]
    if "checks" not in source:
        for error in source.get("errors", []):
            if error.endswith(": invalid separate member count"):
                checks.append(dict(name=error.split(":")[0], status="legacy"))
    return dict(theme_windows=windows, window_ready=sum(w["ready"] for w in windows),
                member_checks=checks, streak_sources=streaks,
                mixed_count=sum(bool(s["previous"] and s["current"] and s["previous"] != s["current"])
                                for s in streaks),
                matched_count=sum(s["status"] == "matched" for s in streaks),
                same_conflict_count=sum(s["status"] == "conflict" and s["previous"] == s["current"]
                                        for s in streaks))


def _trend_day(run, quotes, dates):
    """Use this day's own pools and adjacent trading sessions, never the cutoff's stock list."""
    series = {}
    for stock in run["stocks"]:
        if stock["pool"] != "closed" or (stock.get("streak") or 0) < 2:
            continue
        code = stock["code"]
        bars = [b for b in quotes.get(code, []) if b["date"] in dates]
        if stock.get("price_fen") and any(
                b["date"] == dates[-1] and b.get("close_fen") == stock["price_fen"] for b in bars):
            series[code] = {"bars": bars}
    diagnostics = _diagnostics(run, series, dates)
    coverage = _coverage(run)
    source = run["sources"].get("themes", {})
    issues = {c.get("id") or c["name"]: {"name": c["name"], "status": c["status"]}
              for c in diagnostics["member_checks"]}
    complete = 0
    missing_quotes = {}
    closed = {s["code"] for s in run["stocks"] if s["pool"] == "closed"}
    for theme in run["themes"]:
        codes = {m["code"] for m in theme["members"]}
        if not theme["complete"] or theme.get("expected") != len(codes):
            issues.setdefault(theme["id"], {"name": theme.get("name", theme["id"]), "status": "incomplete"})
            continue
        complete += 1
        if not theme.get("return_window") and not codes.isdisjoint(closed):
            for code, reason in (theme.get("quote_gaps") or {}).items():
                if code in codes:
                    missing_quotes[code] = reason if missing_quotes.get(code, reason) == reason else "conflict"

    windows = diagnostics["theme_windows"]
    streaks = Counter(s["status"] for s in diagnostics["streak_sources"])
    reasons = Counter("incomplete" if not w["complete"] else "quotes" if w["failures"] else "unrecorded"
                      for w in windows if not w["ready"])
    # Without a usable list, absence of a match does not establish zero coverage.
    known = bool(run["themes"] or issues or source.get("status") == "ok")
    return {
        "pools_verified": coverage["pools_verified"], "stocks": coverage["stocks"],
        "matched": coverage["theme_matched"] if coverage["theme_total"] else None,
        "theme_status": source.get("status", "unknown"), "complete": complete if known else None,
        "issues": list(issues.values()) if issues or source.get("status") == "ok" or "checks" in source else None,
        "windows": len(windows), "ready": diagnostics["window_ready"] if windows else None,
        "window_reasons": dict(reasons), "quote_reasons": dict(Counter(missing_quotes.values())),
        "streaks": sum(streaks.values()), "sources": dict(streaks),
        "same": streaks["same"] if streaks and len(dates) == 2 else None,
        "closed_known": run.get("closed") is not None,
        "unknown_streaks": sum(s["pool"] == "closed" and not s.get("streak") for s in run["stocks"]),
    }


def coverage_trend(runs, quotes, sessions, *, calendar_ok):
    """One row per aligned market session. Backfills and gaps carry no inferred metrics."""
    rows = []
    start = len(sessions) - len(runs)
    for i, run in enumerate(runs, start):
        kind = "missing" if run is None else "backfill" if run.get("is_backfill") else "natural"
        row = {"trade_date": sessions[i], "kind": kind, "run_id": run["id"] if run else None}
        if kind == "natural":
            row.update(_trend_day(run, quotes, sessions[max(0, i - 1):i + 1]))
        rows.append(row)
    counts = Counter(r["kind"] for r in rows)
    return {"days": rows, "calendar_ok": calendar_ok,
            "counts": {k: counts[k] for k in ("natural", "backfill", "missing")}}


def overview(run, series, dates, runs):
    """Archive status is frozen. Daily-bar completeness is derived from the present local DB."""
    coverage = _coverage(run)
    prices = Counter(s["price_status"] for s in series.values())
    references = sum(bool(s["bars"]) and type(s["bars"][-1].get("pre_close_fen")) is int
                     and s["bars"][-1]["pre_close_fen"] > 0 for s in series.values())
    sources = []
    for key, label in SOURCE_NAMES.items():
        source = run["sources"].get(key, {})
        status = source.get("status", "unknown")
        sources.append({
            "key": key, "label": label, "status": status, "status_label": STATUS_NAMES.get(status, status),
            "source": source.get("source"), "observed_at": source.get("observed_at"),
            "count": source.get("count"),
            "issues": [source["error"]] if source.get("error") else source.get("errors", []),
        })
    fields = []
    for key, label, rows in (
        ("streak", "连板数（涨停股）", [s for s in run["stocks"] if s["pool"] == "closed"]),
        ("first_seal", "首封时间", run["stocks"]),
        ("last_seal", "末封时间", run["stocks"]),
        ("break_count", "开板次数", run["stocks"]),
    ):
        fields.append({"key": key, "label": label, "missing": sum(s.get(key) is None for s in rows),
                       "total": len(rows)})
    announcements = [i for i in run["items"] if i["kind"] != "attribution"]
    window_missing = sum(len(set(dates) - {b["date"] for b in s["bars"]}) for s in series.values())
    price_issues = []
    attribution_issues = []
    attributed = {i["code"] for i in run["items"] if i["kind"] == "attribution"}
    news = run["sources"].get("news", {})
    for stock in run["stocks"]:
        if stock["pool"] == "closed" and stock["code"] not in attributed:
            gap = news.get("attribution_gaps", {}).get(stock["code"], "unverified")
            reason = GAP_LABELS.get(gap, GAP_LABELS["unverified"])
            if stock["code"].startswith("920") and gap == "unverified":
                reason += "，该股属北交所，需单独核对榜单范围"
            attribution_issues.append({"code": stock["code"], "name": stock.get("name"), "reason": reason})
        status = series.get(stock["code"], {}).get("price_status", "missing")
        if status != "ok":
            reason = "收盘价与股票池冲突" if status == "mismatch" else "未取得可核对的当日日线"
            if not supports_daily(stock["code"]):
                reason = "当前日线适配器尚不支持此证券代码"
            price_issues.append({"code": stock["code"], "name": stock.get("name"), "reason": reason})
    history = [{"trade_date": day, "run_id": item["id"] if item else None,
                **(_coverage(item) if item else {})} for day, item in zip(dates, runs)]
    result = {
        **coverage, **_diagnostics(run, series, dates), "sources": sources, "fields": fields, "history": history,
        "price_ok": prices["ok"], "price_missing": prices["missing"], "price_mismatch": prices["mismatch"],
        "references": references, "announcements": len(announcements),
        "window_days": len(dates), "window_missing": window_missing,
        "price_issues": price_issues, "attribution_issues": attribution_issues,
        "history_conflicts": [dict(issue, code=s["code"], name=s.get("name"))
                              for s in run["stocks"]
                              for issue in same_source_history_conflicts(series.get(s["code"], {}).get("bars", []))],
        "pool_conflicts": [issue for s in run["stocks"]
                           if (issue := pool_conflict(s, run.get("trade_date"), run.get("observed_at")))],
        "published_unknown": sum(not i.get("published_at") for i in announcements),
        "attribution_time_unknown": sum(i["kind"] == "attribution" and not i.get("published_at")
                                        for i in run["items"]),
    }
    theme_source = run["sources"].get("themes", {})
    if any(key in theme_source for key in ("collection_metrics", "quote_metrics")):
        result["collection_metrics"] = {key: theme_source.get(key) for key in ("collection_metrics", "quote_metrics")}
    return result
