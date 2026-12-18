"""Offline checks for the manual plan watch and its bounded, shared cache."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import requests

from src.services import board_watch as watch

NOW = datetime.fromisoformat("2026-12-17T10:00:00+08:00")
DAY = NOW.date()


def _plan(i):
    return dict(code=str(600000 + i), supported=True, trade_date="2026-12-16", run_id=1, groups={"m1": "芯片"})


def _price(now, price=1100, high=1100, age=2):
    return dict(quote_at=(now - timedelta(seconds=age)).isoformat(), price_fen=price, low_fen=950,
                pre_close_fen=1000, high_fen=high, limit_up_fen=1100, limit_down_fen=900)


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=NOW, calls=[], cache=watch.WatchCache())

    def sample(codes, day):
        clock.calls.append(codes)
        return {code: _price(clock.now) for code in codes}

    monkeypatch.setattr(watch, "get_market_now", lambda _: clock.now)
    monkeypatch.setattr(watch, "monotonic", lambda: (clock.now - NOW).total_seconds() + 10000)
    monkeypatch.setattr(watch, "watch_quotes", sample)
    return clock


@pytest.mark.parametrize("hour,minute,expected", [
    (9, 15, "auction"), (9, 25, "closed"), (9, 30, "morning"), (11, 30, "lunch"),
    (13, 0, "afternoon"), (14, 57, "auction"), (15, 0, "closed"),
])
def test_sampling_windows(clock, hour, minute, expected):
    clock.now = NOW.replace(hour=hour, minute=minute)
    result = clock.cache.read([_plan(0)], True, DAY)
    assert result["period"] == expected
    assert bool(clock.calls) == (expected in watch.SESSIONS)


def test_calendar_gaps_and_no_plans_never_fetch(clock, monkeypatch):
    assert not clock.cache.read([], True, DAY)["can_sample"]
    clock.now = NOW + timedelta(days=2)
    assert clock.cache.read([_plan(1)], True, clock.now.date())["period"] == "holiday"
    clock.now = NOW
    monkeypatch.setattr(watch, "get_next_trading_date", lambda *_: None)
    assert clock.cache.read([_plan(1)], True, DAY)["period"] == "unknown"
    monkeypatch.setattr(watch, "get_trading_dates", lambda *_: None)
    assert watch.phase(NOW) == "unknown" and not clock.calls


def test_shared_limit_and_expiration(clock):
    plans = [_plan(i) for i in range(25)]
    assert not clock.cache.read(plans, False, DAY)["stocks"][0]["quote"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: clock.cache.read(plans, True, DAY), range(3)))
    assert len(clock.calls) == 1 and len(clock.calls[0]) == 20
    assert all(r["total"] == 25 and len(r["stocks"]) == 20 and r["cooldown"] == 60 for r in results)
    first = results[0]["stocks"][0]
    assert first["confirmed"] == [dict(name="芯片", seconds=118)]
    clock.now += timedelta(seconds=118)
    stale = clock.cache.read(plans, False, DAY)["stocks"][0]
    assert stale["age"] == 120 and not stale["fresh"] and stale["state"] == "unknown" and not stale["confirmed"]
    assert stale["events"] == first["events"] and len(clock.calls) == 1


def test_partial_timeout_recovery_and_dedup(clock, monkeypatch):
    plans = [_plan(1), _plan(2), dict(_plan(3), run_id=2), dict(_plan(4), groups={})]

    def read():
        result = clock.cache.read(plans, True, DAY)
        clock.now += timedelta(seconds=60)
        return result["stocks"]

    first = read()[0]
    assert first["confirmed"]
    monkeypatch.setattr(watch, "watch_quotes", lambda *_: {"600001": _price(clock.now)})
    partial = read()
    assert not partial[0]["confirmed"] and partial[0]["events"] == first["events"]
    assert partial[1]["missing"] and not partial[1]["fresh"]

    def offline(*args):
        raise requests.Timeout()

    monkeypatch.setattr(watch, "watch_quotes", offline)
    failed = read()[0]
    assert failed["quote"] and failed["missing"] and failed["state"] == "unknown"
    monkeypatch.setattr(watch, "watch_quotes", lambda *_: {
        "600001": _price(clock.now, 1020), "600002": _price(clock.now),
        "600003": _price(clock.now), "600004": _price(clock.now)})
    recovered = read()
    assert not any(s["confirmed"] for s in recovered)
    assert recovered[0]["state"] == "below_after_touch" and len(recovered[0]["events"]) == 2


@pytest.mark.parametrize("age", [-1, 120, 3600])
def test_stale_and_future_never_signal(clock, monkeypatch, age):
    monkeypatch.setattr(watch, "watch_quotes", lambda *_: {"600001": _price(clock.now, age=age)})
    stock = clock.cache.read([_plan(1)], True, DAY)["stocks"][0]
    assert stock["missing"] and not stock["events"] and not stock["fresh"]


def test_bad_limits_and_below():
    assert watch._board(_price(NOW, 1000, 1099)) == "below"
    for value in (None, 0, 1099):
        assert watch._board(dict(_price(NOW), limit_up_fen=value)) == "unknown"
