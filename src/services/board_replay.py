"""As-of theme roles and an explicitly requested, separate next-session answer."""

from datetime import date, datetime, timedelta

from src.core.trading_calendar import get_market_now, get_next_trading_date
from src.repositories import board_archive as repo
from src.services import board_insights, board_outcome, board_practice
from src.services.market_sentiment import SentimentCalendarUnavailable, trading_sessions


def _natural(session, day):
    return repo.preferred([v for v in repo.history(session, day=day, limit=None)
                           if not v["is_backfill"] and v["observed_at"][:10] == str(day)])


def _visible(run):
    cutoff = datetime.fromisoformat(run["observed_at"])
    stocks = []
    for row in run["stocks"]:
        stock = row.copy()
        quote = stock.get("closing_quote")
        if quote and (quote["quote_at"][:10] != run["trade_date"]
                      or datetime.fromisoformat(quote["quote_at"]) > cutoff):
            stock.pop("closing_quote")
        stocks.append(stock)
    return dict(run, stocks=stocks, items=list(board_practice.visible_evidence(run)))


def _prices(run, quotes):
    """Exclude later collection and reference repairs, including on the same day."""
    day = run["trade_date"]
    cutoff = datetime.fromisoformat(run["observed_at"])
    result = {}
    for stock in run["stocks"]:
        code = stock["code"]
        rows = result[code] = []
        for bar in quotes.get(code, []):
            if bar["date"] > day or datetime.fromisoformat(bar["observed_at"]) > cutoff:
                continue
            ref_time = bar.get("reference_observed_at")
            if ref_time and datetime.fromisoformat(ref_time) > cutoff:
                bar = dict(bar, pre_close_fen=None, reference_source=None, reference_observed_at=None)
            rows.append(bar)
        # A verified closing snapshot was saved in the batch before the independent daily bar.
        quote = stock.get("closing_quote")
        if quote and quote["close_fen"] == stock.get("price_fen") and not any(b["date"] == day for b in rows):
            rows.append(dict(quote, date=day, observed_at=quote["quote_at"]))
    return result


def _frame(run, previous, quotes, dates):
    visible = _visible(run)
    prices = _prices(visible, quotes)
    series = board_insights.analyze([previous, visible] if len(dates) > 1 else [visible], prices, dates)
    groups = {}
    for g in series["groups"]:
        if g["roles"] or g["key"].startswith("m"):
            groups[g["key"]] = dict(name=g["name"], count=g["counts"][-1], roles=g["roles"], note=g["note"])
    stocks = {}
    for stock in visible["stocks"]:
        code = stock["code"]
        record = {key: stock.get(key) for key in (
            "name", "streak", "pool", "price_fen", "first_seal", "last_seal",
            "break_count", "turnover_pct", "amount_yuan", "seal_yuan",
        )}
        record["price_status"] = series["stocks"][code]["price_status"]
        record["evidence"] = []
        stocks[code] = record
    for item in visible["items"]:
        if item["code"] in stocks:
            stocks[item["code"]]["evidence"].append({k: item.get(k) for k in (
                "kind", "title", "summary", "source", "published_at", "first_seen_at",
            )})
    return dict(day=run["trade_date"], id=run["id"], observed=run["observed_at"],
                quality=run["quality"], groups=groups, stocks=stocks,
                pools_complete=run["closed"] is not None and run["broken"] is not None)


def evidence(session, current):
    """Never look up the following run or quote while building the question."""
    day = date.fromisoformat(current["trade_date"])
    base = dict(day=str(day), id=current["id"], observed=current["observed_at"], frames=[])
    if current["is_backfill"]:
        return dict(base, notice="该版本为历史补采，无法还原当时可见的题材和消息。请切换到自然采集版本。")
    try:
        days = trading_sessions(day - timedelta(days=45), day)[-11:]
    except SentimentCalendarUnavailable:
        days = []
    if not days or days[-1] != day:
        days = [day]
        base["notice"] = "交易日历未核实，仅展示所选版本。"
    dates = [str(d) for d in days]
    runs = {}
    for d in days[-6:-1]:
        header = _natural(session, d)
        if header:
            runs[str(d)] = repo.detail(session, header["id"])
    runs[str(day)] = current
    codes = sorted({s["code"] for run in runs.values() for s in run["stocks"]})
    quotes = repo.daily_bars(session, codes, days) if codes else {}
    for i in range(max(0, len(days) - 5), len(days)):
        run = runs.get(dates[i])
        previous = runs.get(dates[i - 1]) if i else None
        frame = _frame(run, previous, quotes, dates[:i + 1]) if run else dict(day=dates[i], id=None)
        base["frames"].append(frame)
    return base


def answer(session, current):
    """Grade only closing names from the chosen batch, never a later available substitute day."""
    day = date.fromisoformat(current["trade_date"])
    following = get_next_trading_date("cn", day)
    if current["is_backfill"] or not following or following <= day:
        return {"notice": "缺少当日自然版本或无法确认下一交易日。"}
    now = get_market_now("cn")
    response = {"day": str(following)}
    if now.date() < following or (now.date() == following and now.time() < board_practice.CLOSE):
        return dict(response, notice="尚未到下一交易日的盘后归档时间。")
    header = _natural(session, following)
    if not header or datetime.fromisoformat(header["observed_at"]) > now or header["closed"] is None:
        return dict(response, notice="对应交易日缺少可用的自然收盘档案，不使用其他日期替代。")
    target = repo.detail(session, header["id"])
    cards = [s for s in current["stocks"] if s["pool"] == "closed"]
    quotes = repo.daily_bars(session, [s["code"] for s in cards], [following]) if cards else {}
    outcomes = {}
    for stock in cards:
        code = stock["code"]
        bar = next((b for b in quotes.get(code, []) if b["observed_at"][:10] == str(following)
                    and datetime.fromisoformat(b["observed_at"]) <= now), None)
        ref = bar.get("reference_observed_at") if bar else None
        if ref and (ref[:10] > str(following) or datetime.fromisoformat(ref) > now):
            bar = dict(bar, pre_close_fen=None)
        card = dict(stock, trade_date=str(day), next_date=str(following))
        outcomes[code] = board_outcome.evaluate(card, target, bar)
    return dict(response, id=target["id"], quality=target["quality"], outcomes=outcomes)
