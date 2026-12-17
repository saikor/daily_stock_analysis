"""Collect the missing next-session bar for outstanding plans outside both closing pools."""

from datetime import date
import json
from time import monotonic, sleep

from sqlalchemy import exists, func, select
from sqlalchemy.dialects.sqlite import insert

from data_provider.board_daily import RateLimited, fetch_daily
from src.repositories import board_archive as repo
from src.storage import BoardArchiveBar as Bar, BoardPracticeAttempt as Attempt, BoardPracticeOutcome as Outcome


def _plans(day, run_id):
    """Keep the decision and the private snapshot in SQLite. Return only code and reference price."""
    price = func.json_extract(Attempt.snapshot, "$.price_fen")
    return (
        select(Attempt.code, func.min(price))
        .where(
            Attempt.next_date == day, Attempt.trade_date < day, Attempt.mode == "plan",
            func.json_extract(Attempt.decision, "$.call").in_(("yes", "no")),
            func.json_type(Attempt.snapshot, "$.price_fen") == "integer", price > 0,
            ~exists().where(Outcome.attempt_id == Attempt.id),
            ~exists().where(Bar.code == Attempt.code, Bar.trade_date == day),
            ~exists().where(repo.Stock.code == Attempt.code, repo.Stock.run_id == run_id),
        )
        .group_by(Attempt.code)
        # Different archive revisions must agree on the reference close.
        .having(func.min(price) == func.max(price))
        .order_by(Attempt.code)
    )


def _targets(database, days):
    selected = []
    with database.session_scope() as session:
        for day in sorted(set(days)):
            run = repo.preferred(repo.history(session, day=day, limit=None))
            if not run or run["closed"] is None or run["broken"] is None:
                continue
            for code, price in session.execute(_plans(day, run["id"])):
                selected.append((code, day, price))
    return selected


def _save(database, code, day, price, history):
    # fetch_daily verifies the symbol against the Eastmoney code/market or Tencent symbol key.
    # Sina has no such echo. Outside the pools we have no independent same-day anchor for it.
    rows = history.get("rows")
    if history.get("source") not in ("eastmoney", "tencent") or not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("Expected one symbol-verified quote")
    bar = rows[0]
    if not isinstance(bar, dict) or bar.get("date") != str(day) or bar.get("code", code) != code:
        raise ValueError("Unexpected follow-up quote")
    opening, high, low, close = (bar.get(f"{key}_fen") for key in ("open", "high", "low", "close"))
    previous, volume = bar.get("pre_close_fen"), bar.get("volume_shares")
    if (not all(type(n) is int and n > 0 for n in (opening, high, low, close, previous, volume))
            or previous != price or not (low <= opening <= high and low <= close <= high)):
        raise ValueError("Unverified follow-up prices or volume")
    with database.session_scope() as session:
        result = session.execute(insert(Bar).values(
            code=code, trade_date=day, source=history["source"],
            detail=json.dumps(bar, separators=(",", ":"), allow_nan=False),
        ).on_conflict_do_nothing(index_elements=["code", "trade_date"]))
        if result.rowcount != 1:
            raise ValueError("A concurrent quote was already saved")


def fill_followups(database, days: list[date], *, interval=0.4) -> dict:
    """Fetch one quote per code and day, never holding a database transaction during network I/O."""
    targets = _targets(database, days)
    result = {"requested": len(targets), "saved": 0, "failed": 0, "stopped": False}
    next_start = 0
    failures = 0
    for code, day, price in targets:
        sleep(max(0, next_start - monotonic()))
        next_start = monotonic() + interval
        try:
            history = fetch_daily(code, day, count=1, require_symbol=True)
            _save(database, code, day, price, history)
            result["saved"] += 1
            failures = 0
        except (ValueError, RateLimited) as exc:
            result["failed"] += 1
            failures += 1
            if isinstance(exc, RateLimited) or failures >= 5:
                result["stopped"] = True
                break
    return result
