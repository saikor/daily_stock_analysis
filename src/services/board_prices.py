"""Low-rate, resumable daily history for stocks in the archived closing pools."""

from datetime import date
import json
import logging
from time import monotonic, sleep

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from data_provider.board_daily import RateLimited, fetch_daily
from src.repositories import board_archive as repo
from src.storage import BoardArchiveBar as Bar

logger = logging.getLogger(__name__)


def _targets(database, days):
    anchors = {}
    with database.session_scope() as session:
        for day in sorted(set(days), reverse=True):
            run = repo.preferred(repo.history(session, day=day, limit=None))
            if run is None:
                continue
            rows = session.execute(select(repo.Stock.code, repo.Stock.detail).where(
                repo.Stock.run_id == run["id"]).order_by(repo.Stock.code))
            for code, detail in rows:
                price = json.loads(detail).get("price_fen")
                if price:
                    anchors.setdefault(code, (day, price))
        if not anchors:
            return []
        cached = {(code, day): json.loads(detail)["close_fen"] for code, day, detail in session.execute(
            select(Bar.code, Bar.trade_date, Bar.detail).where(Bar.trade_date.in_(days))
        )}
    return [(code, day, price) for code, (day, price) in anchors.items()
            if cached.get((code, day)) != price]


def _store(database, code, day, price, result):
    rows = result["rows"]
    if not rows or rows[-1]["date"] != str(day) or rows[-1]["close_fen"] != price:
        raise ValueError("The closing quote does not match the archived pool")
    values = []
    for row in rows:
        bar_day = date.fromisoformat(row["date"])
        if bar_day > day:
            raise ValueError("Future price in history")
        values.append({"code": code, "trade_date": bar_day, "source": result["source"],
                       "detail": json.dumps(row, separators=(",", ":"), allow_nan=False)})
    with database.session_scope() as session:
        session.execute(insert(Bar).on_conflict_do_nothing(index_elements=["code", "trade_date"]), values)
        anchor = session.get(Bar, (code, day))
        if json.loads(anchor.detail)["close_fen"] != price:
            raise ValueError("Previously saved price conflicts with closing pool")


def fill_prices(database, days: list[date], *, interval=0.4, sina_only=False) -> dict:
    """One synchronous request at a time. No open DB transaction while waiting for a quote."""
    targets = _targets(database, days)
    result = {"requested": len(targets), "saved": 0, "failed": 0, "stopped": False}
    next_start = 0
    failures = 0
    fallback_streak = 0
    for code, day, price in targets:
        sleep(max(0, next_start - monotonic()))
        next_start = monotonic() + interval
        try:
            if sina_only or fallback_streak >= 2:
                history = fetch_daily(code, day, sina_only=True)
            else:
                history = fetch_daily(code, day)
            _store(database, code, day, price, history)
            fallback_streak = fallback_streak + 1 if history["source"] == "sina" else 0
            result["saved"] += 1
            failures = 0
        except (ValueError, RateLimited) as exc:
            fallback_streak = 0
            logger.warning("Daily bars skipped for %s on %s: %s", code, day, exc)
            result["failed"] += 1
            failures += 1
            if isinstance(exc, RateLimited) or failures >= 5:
                result["stopped"] = True
                break
    return result
