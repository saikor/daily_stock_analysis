"""Read-only plan watch. A single bounded quote batch is shared by all tabs in this process."""

from collections import defaultdict
from datetime import datetime, time
import json
from math import ceil
from threading import Lock
from time import monotonic

import requests
from sqlalchemy import select

from data_provider.board_daily import supports_daily
from data_provider.board_snapshot import watch_quotes
from src.core.trading_calendar import get_market_now, get_next_trading_date, get_trading_dates
from src.repositories.board_practice import Attempt

MAX_CODES = 20
INTERVAL = 60
MAX_AGE = 120
SESSIONS = {"morning": (time(9, 30), time(11, 30)), "afternoon": (time(13), time(14, 57))}


def phase(now):
    today = now.date()
    dates = get_trading_dates("cn", today, today)
    if dates is None:
        return "unknown"
    if not len(dates):
        return "holiday"
    clock = now.time()
    for key, (start, end) in SESSIONS.items():
        if start <= clock < end:
            return key
    if time(9, 15) <= clock < time(9, 25) or time(14, 57) <= clock < time(15):
        return "auction"
    if time(11, 30) <= clock < time(13):
        return "lunch"
    return "closed"


def plans(session, day):
    """Keep the first judgement per security, including a first decision to skip."""
    rows = session.scalars(select(Attempt).where(Attempt.next_date == day, Attempt.mode == "plan")
                           .order_by(Attempt.id))
    seen, result = set(), []
    for row in rows:
        if row.code in seen:
            continue
        seen.add(row.code)
        decision = json.loads(row.decision)
        if decision["call"] == "skip":
            continue
        card = json.loads(row.snapshot)
        screen = card["screen"]
        groups = {g["key"]: g["name"] for g in card["groups"]
                  if g.get("key") and g["kind"] == "m" and g["counts"] and g["counts"][-1] is not None}
        result.append(dict(id=row.id, code=row.code, run_id=row.run_id, name=card["name"], theme=screen["theme"],
                           selected=screen["selected"], rank=screen["rank"], groups=groups,
                           trade_date=str(row.trade_date), call=decision["call"], watch=decision["watch"],
                           invalidation=decision["invalidation"], supported=supports_daily(row.code)))
    return sorted(result, key=lambda p: (not p["supported"], not p["selected"], p["rank"] or 99, p["id"]))


def _board(q):
    price, ref = q["price_fen"], q["pre_close_fen"]
    upper, lower = q["limit_up_fen"], q["limit_down_fen"]
    if not (upper and lower and 0 < lower < ref < upper
            and lower <= q["low_fen"] <= price <= q["high_fen"] <= upper):
        return "unknown"
    if price == upper:
        return "at_limit"
    return "below_after_touch" if q["high_fen"] == upper else "below"


def _fresh(stamp, now, period):
    return (period in SESSIONS and stamp.date() == now.date() and stamp.time() >= SESSIONS[period][0]
            and 0 <= (now - stamp).total_seconds() < MAX_AGE)


class WatchCache:
    """Cache market data only. Never keep decisions, free text or DB sessions between requests."""

    def __init__(self):
        self.lock = Lock()
        self.key = None
        self.deadline = 0
        self.last = {}
        self.events = {}
        self.failed = False
        self.missing = set()

    def _sample(self, codes, now, period):
        self.deadline = monotonic() + INTERVAL
        try:
            quotes = watch_quotes(codes, now.date())
        except (ValueError, requests.RequestException):
            quotes = {}
        received = get_market_now("cn")
        same_period = phase(received) == period
        self.failed = not quotes
        self.missing = set(codes)
        for code, quote in quotes.items():
            stamp = datetime.fromisoformat(quote["quote_at"])
            prior = self.last.get(code)
            if prior and stamp < datetime.fromisoformat(prior["quote_at"]):
                continue
            if not same_period or not _fresh(stamp, received, period):
                if prior is None and stamp.date() == now.date() and stamp <= received:
                    self.last[code] = dict(quote, sampled_at=received.isoformat())
                continue
            self.missing.discard(code)
            state = _board(quote)
            if state != "unknown":
                history = self.events.setdefault(code, {})
                history.setdefault(state, quote["quote_at"])
            self.last[code] = dict(quote, sampled_at=received.isoformat())
        return received

    def read(self, entries, refresh, day):
        pool = entries[:MAX_CODES]
        codes = tuple(p["code"] for p in pool if p["supported"])
        with self.lock:
            now = get_market_now("cn")
            period = phase(now) if now.date() == day else "unknown"
            if self.key != (day, codes):
                self.key = (day, codes)
                self.last, self.events, self.missing = {}, {}, set()
                self.failed = False
            if codes and period in SESSIONS:
                if any(get_next_trading_date("cn", datetime.fromisoformat(d).date()) != day
                       for d in {p["trade_date"] for p in pool}):
                    period = "unknown"
                elif refresh and monotonic() >= self.deadline:
                    now = self._sample(codes, now, period)
                    period = phase(now) if now.date() == day else "unknown"
            end = datetime.combine(day, SESSIONS[period][1], now.tzinfo) if period in SESSIONS else None
            stocks, lifetimes = [], defaultdict(list)
            for plan in pool:
                code = plan["code"]
                quote = self.last.get(code)
                stamp = datetime.fromisoformat(quote["quote_at"]) if quote else None
                age = (now - stamp).total_seconds() if stamp else None
                fresh = bool(stamp and code not in self.missing and _fresh(stamp, now, period))
                state = _board(quote) if fresh else "unknown"
                if state == "at_limit":
                    for key in plan["groups"]:
                        lifetimes[plan["run_id"], key].append(MAX_AGE - age)
                stocks.append(dict(plan, quote=quote, age=age, fresh=fresh, state=state,
                                   events=dict(self.events.get(code, {})), missing=code in self.missing))
            for stock in stocks:
                stock["confirmed"] = []
                for key, name in stock["groups"].items():
                    times = lifetimes[stock["run_id"], key]
                    if len(times) >= 2 and stock["fresh"]:
                        stock["confirmed"].append(dict(name=name, seconds=sorted(times)[-2]))
            return dict(day=str(day), period=period, now=now.isoformat(), total=len(entries),
                        max_age=MAX_AGE, stocks=stocks, failed=self.failed, source="tencent",
                        can_sample=bool(end and codes), remaining=(end - now).total_seconds() if end else 0,
                        cooldown=max(0, ceil(self.deadline - monotonic())))


CACHE = WatchCache()


def observe(session, *, refresh=False):
    day = get_market_now("cn").date()
    entries = plans(session, day)
    session.close()  # Release SQLite resources before any network I/O.
    return CACHE.read(entries, refresh, day)
