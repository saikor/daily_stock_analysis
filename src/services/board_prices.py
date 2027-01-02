"""Low-rate, resumable daily history for stocks in the archived closing pools."""

from datetime import date
import json
import logging
from time import monotonic, sleep

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from data_provider.board_daily import RateLimited, fetch_daily
from src.core.trading_calendar import get_market_now
from src.repositories import board_archive as repo
from src.storage import BoardArchiveBar as Bar

logger = logging.getLogger(__name__)
OHLCV = ("open_fen", "high_fen", "low_fen", "close_fen", "volume_shares")


def history_match(anchor, previous):
    """Only an identical prior session in the anchor's dated response can bridge suppliers."""
    if (not anchor or not previous or anchor.get("source") not in ("eastmoney", "tencent")
            or not anchor.get("observed_at", "").startswith(anchor["date"] + "T")
            or anchor["observed_at"][11:19] < "15:30:00" or previous["date"] >= anchor["date"]
            or previous.get("observed_at", "")[:10] > anchor["date"]
            or not previous.get("full_day", True) or not anchor.get("full_day", True)):
        return "unknown"
    evidence = anchor.get("comparison_history", {}).get(previous["date"])
    if not evidence:
        return "unknown"
    if not all(type(previous.get(k)) is int and previous[k] > 0 and previous[k] == evidence.get(k)
               for k in OHLCV):
        return "conflict"
    return "matched"


def same_source_history_conflicts(bars):
    """Describe contradictory saved proofs without replacing either observation.

    Missing or unusable proof does not establish a conflict. Use the existing
    exact OHLCV and dated-proof checks, including for non-adjacent saved pairs.
    """
    by_date = {b["date"]: b for b in bars}
    conflicts = []
    for day, anchor in sorted(by_date.items()):
        for prior_day, proof in sorted(anchor.get("comparison_history", {}).items()):
            previous = by_date.get(prior_day)
            if (not previous or anchor.get("source") != previous.get("source")
                    or history_match(anchor, previous) != "conflict"):
                continue
            fields = {k: {"original": previous.get(k), "comparison": proof.get(k)} for k in OHLCV
                      if type(previous.get(k)) is not int or previous[k] <= 0 or previous[k] != proof.get(k)}
            conflicts.append({"anchor_date": day, "previous_date": prior_day, "source": anchor["source"],
                              "anchor_observed_at": anchor["observed_at"],
                              "previous_observed_at": previous.get("observed_at"), "fields": fields})
    return conflicts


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
        # Keep at most two prior rows already returned by a symbol-verified request.
        # Attach to the new day only. Never update yesterday's snapshot or its source.
        if (bar_day == day and len(rows) > 1 and result.get("code") == code
                and result["source"] in ("eastmoney", "tencent") and get_market_now("cn").date() == day):
            row = dict(row, comparison_history={
                b["date"]: {k: b.get(k) for k in OHLCV} for b in rows[-3:-1] if b["date"] < str(day)
            })
        values.append({"code": code, "trade_date": bar_day, "source": result["source"],
                       "detail": json.dumps(row, separators=(",", ":"), allow_nan=False)})
    with database.session_scope() as session:
        session.execute(insert(Bar).on_conflict_do_nothing(index_elements=["code", "trade_date"]), values)
        anchor = session.get(Bar, (code, day))
        if json.loads(anchor.detail)["close_fen"] != price:
            raise ValueError("Previously saved price conflicts with closing pool")


def supplement_reference(session, code, day, result):
    """Add a dated, independently checked reference without replacing the original daily quote."""
    rows = result["rows"]
    if result.get("code") != code or result.get("source") != "eastmoney" or len(rows) < 2:
        raise ValueError("Missing identified history")
    previous, fresh = rows[-2:]
    ref = fresh.get("pre_close_fen")
    if (fresh["date"] != str(day) or previous["date"] >= fresh["date"] or type(ref) is not int
            or ref <= 0 or previous["close_fen"] != ref):
        raise ValueError("Unverified or adjusted reference")
    anchor = session.get(Bar, (code, day))
    prior = session.get(Bar, (code, date.fromisoformat(previous["date"])))
    if not anchor or not prior or json.loads(prior.detail)["close_fen"] != ref:
        raise ValueError("Missing matching historical close")
    saved = json.loads(anchor.detail)
    if any(saved[k] != fresh[k] for k in ("date", "open_fen", "high_fen", "low_fen", "close_fen")):
        raise ValueError("History differs from saved quote")
    if saved.get("pre_close_fen") == ref:
        return False
    if saved.get("pre_close_fen") is not None:
        raise ValueError("Existing reference differs")
    saved.update(pre_close_fen=ref, reference_source="eastmoney", reference_observed_at=get_market_now("cn").isoformat())
    anchor.detail = json.dumps(saved, separators=(",", ":"), allow_nan=False)
    return True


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
            if sina_only or (fallback_streak >= 2 and not code.startswith("920")):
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
