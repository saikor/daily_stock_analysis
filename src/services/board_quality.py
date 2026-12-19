"""Describe the selected archive's coverage without treating missing observations as zero."""

from collections import Counter

from data_provider.board_daily import supports_daily
from src.services.board_prices import history_match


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
                              for k in ("closed", "broken")),
    }


def _diagnostics(run, series, dates):
    closed = {s["code"] for s in run["stocks"] if s["pool"] == "closed"}
    windows, streaks = [], []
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
                mixed_count=sum(s["status"] not in ("same", "missing") for s in streaks),
                matched_count=sum(s["status"] == "matched" for s in streaks))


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
    return {
        **coverage, **_diagnostics(run, series, dates), "sources": sources, "fields": fields, "history": history,
        "price_ok": prices["ok"], "price_missing": prices["missing"], "price_mismatch": prices["mismatch"],
        "references": references, "announcements": len(announcements),
        "window_days": len(dates), "window_missing": window_missing,
        "price_issues": price_issues, "attribution_issues": attribution_issues,
        "published_unknown": sum(not i.get("published_at") for i in announcements),
        "attribution_time_unknown": sum(i["kind"] == "attribution" and not i.get("published_at")
                                        for i in run["items"]),
    }
