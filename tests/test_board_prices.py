"""Offline integration checks for date-bounded, idempotent daily bar acquisition."""

from datetime import date, datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from data_provider import board_daily
from data_provider.board_daily import RateLimited
from src.repositories import board_archive as repo
from src.services import board_prices
from src.storage import Base, BoardArchiveBar


EARLY = date(2026, 12, 11)
PREVIOUS = date(2026, 12, 14)
TODAY = date(2026, 12, 15)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'prices.sqlite'}")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in (
        repo.Run, repo.Stock, repo.Member, repo.Theme, repo.Evidence, repo.Link, BoardArchiveBar)])
    try:
        yield SimpleNamespace(session_scope=sessionmaker(bind=engine).begin)
    finally:
        engine.dispose()


@pytest.fixture
def fetch(monkeypatch):
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    daily = Mock()
    monkeypatch.setattr(board_prices, "fetch_daily", daily)
    return daily


def _archive(db, day, closing, *, broken=None, partial=False):
    observed = datetime.fromisoformat(f"{day}T{18 if partial else 16}:30:00+08:00")
    sources = {"closed": {"status": "ok"}, "broken": {"status": "unavailable" if partial else "ok"}}
    stocks = [
        {"code": code, "name": "样本", "pool": pool, "price_fen": price}
        for pool, mapping in (("closed", closing), ("broken", broken or {}))
        for code, price in mapping.items()
    ]
    return repo.save(db, day, observed, sources, stocks, [], [])


def _bar(day, close=1000, volume=8000):
    return {
        "date": day.isoformat(), "open_fen": close - 20, "high_fen": close, "low_fen": close - 40,
        "close_fen": close, "volume_shares": volume, "amount_yuan": None, "pre_close_fen": None,
    }


def _response(*rows, source="eastmoney"):
    return {"source": source, "url": "https://example.org/history", "rows": list(rows)}


@pytest.mark.parametrize("case", ["missing", "same", "wrong_day", "early", "partial", "unsupported", "cross"])
def test_same_source_conflict_requires_existing_usable_dated_proof(case):
    from copy import deepcopy

    prior = dict(_bar(PREVIOUS), source="eastmoney", observed_at=f"{PREVIOUS}T16:00:00+08:00")
    current = dict(_bar(TODAY), source="eastmoney", observed_at=f"{TODAY}T16:00:00+08:00",
                   comparison_history={str(PREVIOUS): {k: prior[k] for k in board_prices.OHLCV}})
    if case != "same":
        current["comparison_history"][str(PREVIOUS)]["volume_shares"] += 1
    if case == "missing":
        current.pop("comparison_history")
    elif case == "wrong_day":
        current["observed_at"] = f"{PREVIOUS}T16:00:00+08:00"
    elif case == "early":
        current["observed_at"] = f"{TODAY}T15:29:59+08:00"
    elif case == "partial":
        prior["full_day"] = False
    elif case == "unsupported":
        current["source"] = prior["source"] = "sina"
    elif case == "cross":
        prior["source"] = "tencent"
    bars = [current, prior]
    original = deepcopy(bars)
    assert board_prices.same_source_history_conflicts(bars) == []
    assert bars == original


def _bars(db):
    with db.session_scope() as session:
        return {
            (bar.code, bar.trade_date): (bar.source, bar.observed_at, json.loads(bar.detail))
            for bar in session.scalars(select(BoardArchiveBar))
        }


def _counts(result):
    return result["requested"], result["saved"], result["failed"], result["stopped"]


def test_reference_repair_retains_quote_and_checks_prices(db):
    code = "603319"
    board_prices._store(db, code, TODAY, 1100, _response(_bar(PREVIOUS), _bar(TODAY, 1100), source="sina"))
    result = dict(_response(_bar(PREVIOUS), dict(_bar(TODAY, 1100), pre_close_fen=1000)), code=code)
    with db.session_scope() as session:
        row = session.get(repo.Bar, (code, TODAY))
        old = row.observed_at
        result["rows"][-1]["high_fen"] += 1
        with pytest.raises(ValueError):
            board_prices.supplement_reference(session, code, TODAY, result)
        result["rows"][-1]["high_fen"] -= 1
        assert board_prices.supplement_reference(session, code, TODAY, result)
        assert not board_prices.supplement_reference(session, code, TODAY, result)
        assert row.source == "sina" and row.observed_at == old
        assert json.loads(row.detail)["reference_source"] == "eastmoney"


def test_select_preferred_per_session_and_latest_priced_anchor_once(db, fetch):
    _archive(db, EARLY, {"000005": 1050})  # Outside the requested sessions.
    _archive(db, PREVIOUS, {"000001": 900, "000002": 920})
    _archive(db, TODAY, {"000001": 990, "000002": None, "000004": None}, broken={"000003": 945})
    _archive(db, TODAY, {"000001": 500, "000006": 1080}, partial=True)
    expected = {"000001": (TODAY, 990), "000002": (PREVIOUS, 920), "000003": (TODAY, 945)}

    def load(code, day, count=30):
        anchor, price = expected[code]
        assert day == anchor
        return _response(_bar(day, price))

    fetch.side_effect = load
    days = [TODAY, PREVIOUS, TODAY]
    assert _counts(board_prices.fill_prices(db, days, interval=0)) == (3, 3, 0, False)
    assert fetch.call_count == 3
    assert set(_bars(db)) == {(code, day) for code, (day, _) in expected.items()}
    fetch.reset_mock()
    assert _counts(board_prices.fill_prices(db, [PREVIOUS, TODAY], interval=0)) == (0, 0, 0, False)
    fetch.assert_not_called()


def test_beijing_tries_verified_source_after_two_sina_fallbacks(db, fetch):
    _archive(db, TODAY, {"000001": 1000, "000002": 1000, "920876": 1924})
    fetch.side_effect = [_response(_bar(TODAY), source="sina"), _response(_bar(TODAY), source="sina"),
                         _response(_bar(TODAY, 1924))]
    assert _counts(board_prices.fill_prices(db, [TODAY], interval=0)) == (3, 3, 0, False)
    fetch.assert_called_with("920876", TODAY)


@pytest.mark.parametrize("wrong", [None, "volume_shares", "close_fen", "high_fen", "low_fen", "open_fen"])
def test_same_response_verifies_prior_bar_without_overwriting_it(db, fetch, monkeypatch, wrong):
    code = "000001"
    monkeypatch.setattr(board_prices, "get_market_now", lambda _: datetime.combine(TODAY, datetime.min.time()))
    board_prices._store(db, code, PREVIOUS, 1000, _response(_bar(PREVIOUS)))
    original = _bars(db)
    _archive(db, TODAY, {code: 1100})
    prior = _bar(PREVIOUS)
    if wrong:
        prior[wrong] += 1
    fetch.return_value = dict(_response(prior, _bar(TODAY, 1100), source="tencent"), code=code)
    assert board_prices.fill_prices(db, [TODAY], interval=0)["saved"] == 1
    assert board_prices.fill_prices(db, [TODAY], interval=0)["requested"] == 0
    assert fetch.call_count == 1 and _bars(db)[code, PREVIOUS] == original[code, PREVIOUS]
    bar = dict(_bars(db)[code, TODAY][2], source="tencent", observed_at=str(TODAY) + "T16:40:10+08:00")
    assert board_prices.history_match(bar, _bar(PREVIOUS)) == ("conflict" if wrong else "matched")
    assert board_prices.history_match(bar, _bar(EARLY)) == "unknown"
    bar["observed_at"] = "2026-12-16T16:40:10+08:00"
    assert board_prices.history_match(bar, _bar(PREVIOUS)) == "unknown"


def test_overlapping_windows_preserve_original_source_observation_and_prices(db, fetch):
    _archive(db, PREVIOUS, {"000001": 1000})
    fetch.return_value = _response(_bar(EARLY, 980), _bar(PREVIOUS))
    assert _counts(board_prices.fill_prices(db, [PREVIOUS], interval=0)) == (1, 1, 0, False)
    before = _bars(db)
    assert len(before) == 2
    source, stamp, detail = before["000001", PREVIOUS]
    assert source == "eastmoney" and stamp is not None
    assert detail["close_fen"] == 1000 and detail["volume_shares"] == 8000

    _archive(db, TODAY, {"000001": 1100})
    fetch.return_value = _response(_bar(PREVIOUS, volume=9999), _bar(TODAY, 1100), source="tencent")
    assert _counts(board_prices.fill_prices(db, [PREVIOUS, TODAY], interval=0)) == (1, 1, 0, False)
    after = _bars(db)
    assert len(after) == 3
    assert all(after[key] == value for key, value in before.items())
    assert after["000001", TODAY][0] == "tencent"
    assert after["000001", TODAY][2]["close_fen"] == 1100


def test_mismatched_close_discards_entire_window_and_remains_retryable(db, fetch):
    _archive(db, TODAY, {"000001": 1000})
    fetch.return_value = _response(_bar(PREVIOUS, 950), _bar(TODAY, 999))
    assert _counts(board_prices.fill_prices(db, [TODAY], interval=0)) == (1, 0, 1, False)
    assert not _bars(db)
    fetch.return_value = _response(_bar(TODAY))
    assert _counts(board_prices.fill_prices(db, [TODAY], interval=0)) == (1, 1, 0, False)


def test_rate_limit_stops_immediately_preserving_commits_and_retry_skips_them(db, fetch):
    _archive(db, TODAY, {"000001": 1000, "000002": 1000, "000003": 1000})
    fetch.side_effect = [_response(_bar(TODAY)), RateLimited("60")]
    result = board_prices.fill_prices(db, [TODAY], interval=0)
    assert _counts(result) == (3, 1, 1, True)
    assert fetch.call_count == 2
    saved = _bars(db)
    assert len(saved) == 1
    fetch.reset_mock()
    fetch.side_effect = None
    fetch.return_value = _response(_bar(TODAY))
    assert _counts(board_prices.fill_prices(db, [TODAY], interval=0)) == (2, 2, 0, False)
    assert fetch.call_count == 2
    assert len(_bars(db)) == 3


def test_only_consecutive_failures_trip_the_breaker(db, fetch):
    _archive(db, TODAY, {f"{i:06}": 1000 for i in range(1, 12)})
    fetch.side_effect = [ValueError("offline")] * 4 + [_response(_bar(TODAY))] + [ValueError("offline")] * 5
    result = board_prices.fill_prices(db, [TODAY], interval=0)
    assert _counts(result) == (11, 1, 9, True)
    assert fetch.call_count == 10
    assert len(_bars(db)) == 1


def test_no_session_never_fetches_an_unrelated_archive(db, fetch):
    _archive(db, TODAY, {"000001": 1000})
    assert _counts(board_prices.fill_prices(db, [PREVIOUS], interval=0)) == (0, 0, 0, False)
    fetch.assert_not_called()


def test_auto_avoids_repeated_primary_outages_after_two_verified_fallbacks(db, fetch):
    _archive(db, TODAY, {"000001": 1000, "000002": 1000, "000003": 1000})
    fetch.return_value = _response(_bar(TODAY), source="sina")
    assert _counts(board_prices.fill_prices(db, [TODAY], interval=0)) == (3, 3, 0, False)
    assert [call.kwargs for call in fetch.call_args_list] == [{}, {}, {"sina_only": True}]


@pytest.mark.parametrize("window", [[], [_bar(EARLY)], [_bar(TODAY), _bar(PREVIOUS)]])
def test_no_stale_or_future_quotes_even_if_closing_price_matches(db, fetch, window):
    _archive(db, PREVIOUS, {"000001": 1000})
    fetch.return_value = _response(*window)
    assert _counts(board_prices.fill_prices(db, [PREVIOUS], interval=0)) == (1, 0, 1, False)
    assert not _bars(db)


def test_concurrent_conflicting_anchor_rolls_back_other_new_bars(db, fetch):
    _archive(db, TODAY, {"000001": 1000})

    def competing_observation(code, day, count=30):
        # A second writer publishes this code after target selection, before this batch commits.
        with db.session_scope() as session:
            session.add(BoardArchiveBar(code=code, trade_date=day, source="tencent",
                                        detail=json.dumps(_bar(day, 999))))
        return _response(_bar(PREVIOUS, 950), _bar(day, 1000))

    fetch.side_effect = competing_observation
    assert _counts(board_prices.fill_prices(db, [TODAY], interval=0)) == (1, 0, 1, False)
    persisted = _bars(db)
    assert set(persisted) == {("000001", TODAY)}
    assert persisted["000001", TODAY][0] == "tencent"
    assert persisted["000001", TODAY][2]["close_fen"] == 999


@pytest.fixture
def wire(monkeypatch):
    """Freeze the clock and HTTP only; keep provider parsing and persistence real."""
    now = datetime.fromisoformat("2026-12-21T16:40:10+08:00")
    monkeypatch.setattr(board_daily, "get_market_now", lambda _: now)
    monkeypatch.setattr(board_prices, "get_market_now", lambda _: now)
    column = BoardArchiveBar.__table__.c.observed_at
    monkeypatch.setattr(column, "_default_description_tuple", column._default_description_tuple._replace(
        arg=lambda ctx: (now - timedelta(hours=8)).replace(tzinfo=None)))
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    get = Mock()
    monkeypatch.setattr(board_daily.requests, "get", get)
    return get


def _wire_response(source, rows, *, code="000001"):
    """Provider-native prices and volume units, with the actual security echo."""
    def prices(bar):
        return [bar["date"], *(str(bar[k] / 100) for k in
                               ("open_fen", "close_fen", "high_fen", "low_fen")),
                str(bar["volume_shares"] / 100)]

    if source == "eastmoney":
        payload = {"rc": 0, "data": {"market": 0, "code": code, "klines": [
            ",".join([*prices(b), "100000", "0", "0", "0", "0"]) for b in rows]}}
    elif source == "tencent":
        payload = {"code": 0, "data": {"sz" + code: {"day": [prices(b) for b in rows]}}}
    else:
        payload = [dict(zip(("day", "open", "close", "high", "low", "volume"),
                            [*prices(b)[:5], str(b["volume_shares"])])) for b in rows]
    response = Mock(status_code=200)
    response.json.return_value = payload
    return response


def _wire_history(wire, source, rows, **kwargs):
    wire.side_effect = ([Mock(status_code=503)] if source == "tencent" else []) + [
        _wire_response(source, rows, **kwargs)]


@pytest.mark.parametrize("source", ["eastmoney", "tencent"])
@pytest.mark.parametrize("conflict", [None, *board_prices.OHLCV])
@pytest.mark.parametrize("same_source", [False, True])
def test_http_to_archive_keeps_cross_weekend_proof_and_original_history(db, wire, source, conflict, same_source):
    friday, monday = date(2026, 12, 18), date(2026, 12, 21)
    prior, current = _bar(friday), _bar(monday, 1100, volume=6000)
    other = source if same_source else "tencent" if source == "eastmoney" else "eastmoney"
    _wire_history(wire, other, [prior])
    board_prices._store(db, "000001", friday, 1000, board_daily.fetch_daily("000001", friday))
    before = _bars(db)
    changed = dict(prior)
    if conflict:
        changed[conflict] += -100 if conflict == "low_fen" else 100
        if conflict in ("open_fen", "close_fen"):
            changed["high_fen"] += 100
    _archive(db, monday, {"000001": 1100})
    _wire_history(wire, source, [changed, current])
    assert _counts(board_prices.fill_prices(db, [monday], interval=0)) == (1, 1, 0, False)
    after = _bars(db)
    assert after["000001", friday] == before["000001", friday]
    assert after["000001", monday][2]["comparison_history"] == {
        str(friday): {k: changed[k] for k in board_prices.OHLCV}}
    with db.session_scope() as session:
        bars = {b["date"]: b for b in repo.daily_bars(session, ["000001"], [friday, monday])["000001"]}
    assert board_prices.history_match(bars[str(monday)], bars[str(friday)]) == ("conflict" if conflict else "matched"), bars
    detected = board_prices.same_source_history_conflicts(list(bars.values()))
    assert bool(detected) == bool(same_source and conflict)
    if detected:
        assert detected[0]["source"] == source
        assert detected[0]["fields"][conflict] == {
            "original": prior[conflict], "comparison": changed[conflict]}
    calls = wire.call_count
    assert board_prices.fill_prices(db, [monday], interval=0)["requested"] == 0
    assert wire.call_count == calls and _bars(db) == after


@pytest.mark.parametrize("source", ["eastmoney", "tencent"])
@pytest.mark.parametrize("case", ["wrong_code", "single", "late", "sina"])
def test_http_to_archive_does_not_invent_comparison_evidence(db, wire, source, case, monkeypatch):
    friday, monday = date(2026, 12, 18), date(2026, 12, 21)
    rows = [_bar(friday), _bar(monday, 1100)]
    if case == "single":
        rows = rows[-1:]
    if case == "late":
        now = datetime.fromisoformat("2026-12-22T16:40:10+08:00")
        monkeypatch.setattr(board_daily, "get_market_now", lambda _: now)
        monkeypatch.setattr(board_prices, "get_market_now", lambda _: now)
    if case == "sina":
        source = "sina"
    _wire_history(wire, source, rows, code="000002" if case == "wrong_code" else "000001")
    if case == "wrong_code":
        # Fail all remaining providers, instead of letting another security pass on close alone.
        wire.side_effect = list(wire.side_effect) + [Mock(status_code=503)] * 2
    _archive(db, monday, {"000001": 1100})
    result = board_prices.fill_prices(db, [monday], interval=0, sina_only=case == "sina")
    assert (result["saved"], result["failed"]) == ((0, 1) if case == "wrong_code" else (1, 0))
    assert all("comparison_history" not in detail for _, _, detail in _bars(db).values())
    if case == "wrong_code":
        assert not _bars(db)


@pytest.mark.parametrize("source", ["eastmoney", "tencent"])
def test_http_to_archive_never_enriches_an_existing_day_or_response(db, wire, source):
    friday, monday = date(2026, 12, 18), date(2026, 12, 21)
    _wire_history(wire, source, [_bar(monday, 1100)])
    original = board_daily.fetch_daily("000001", monday)
    board_prices._store(db, "000001", monday, 1100, original)
    before = _bars(db)
    _wire_history(wire, source, [_bar(friday), _bar(monday, 1100)])
    fresh = board_daily.fetch_daily("000001", monday)
    board_prices._store(db, "000001", monday, 1100, fresh)
    assert _bars(db)["000001", monday] == before["000001", monday]
    assert "comparison_history" not in fresh["rows"][-1]
