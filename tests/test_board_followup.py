"""Exercise follow-up selection and quote validation in an isolated, offline practice book."""

from datetime import date, datetime
import json
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import uuid4

import pytest
import requests
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from data_provider.board_daily import RateLimited
from src.repositories import board_archive as repo
from src.services import board_followup as followup
from src.storage import Base, BoardArchiveBar as Bar, BoardPracticeAttempt as Attempt, BoardPracticeOutcome as Outcome


PRIOR = date(2026, 12, 11)
DAY = date(2026, 12, 14)
LATER = date(2026, 12, 15)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'practice.sqlite'}")
    tables = (repo.Run, repo.Stock, repo.Member, repo.Theme, repo.Evidence, repo.Link, Bar, Attempt, Outcome)
    Base.metadata.create_all(engine, tables=[m.__table__ for m in tables])
    try:
        database = SimpleNamespace(session_scope=sessionmaker(bind=engine).begin)
        database.prior = _archive(database, PRIOR)
        yield database
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def fetch(monkeypatch):
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    daily = Mock()
    monkeypatch.setattr(followup, "fetch_daily", daily)
    return daily


def _archive(db, day=DAY, *, closed=(), broken=(), missing=None):
    stamp = datetime.fromisoformat(f"{day}T{18 if missing else 16}:00:00+08:00")
    sources = {k: {"status": "unavailable" if k == missing else "ok"} for k in ("closed", "broken")}
    rows = [{"code": c, "pool": pool, "name": "样本"} for pool, codes in (("closed", closed), ("broken", broken))
            for c in codes]
    return repo.save(db, day, stamp, sources, rows, [], [])["id"]


def _plan(db, code="000001", *, mode="plan", choice="yes", price=1000, revealed=None, day=DAY):
    when = datetime(2026, 12, 11, 10, 0)
    with db.session_scope() as session:
        row = Attempt(
            request_id=uuid4().hex,
            run_id=db.prior, trade_date=PRIOR, next_date=day, code=code, mode=mode, created_at=when,
            decision=json.dumps({"call": choice, "reason": "private hypothesis"}),
            snapshot=json.dumps({"price_fen": price, "code": code}), note="private debrief",
        )
        session.add(row)
        session.flush()
        if revealed:
            session.add(Outcome(attempt_id=row.id, run_id=revealed, revealed_at=when, result='{"status":"unknown"}'))


def _quote(day=DAY, source="eastmoney", **overrides):
    bar = {
        "date": str(day), "pre_close_fen": 1000, "open_fen": 990, "low_fen": 970, "high_fen": 1020,
        "close_fen": 1010, "volume_shares": 2000, "amount_yuan": None, **overrides,
    }
    return {"source": source, "rows": [bar]}


def _saved(db):
    with db.session_scope() as session:
        return {(b.code, b.trade_date): (b.source, b.observed_at, json.loads(b.detail))
                for b in session.scalars(select(Bar))}


def _run(db, *days):
    result = followup.fill_followups(db, list(days) or [DAY], interval=0)
    return result["requested"], result["saved"], result["failed"], result["stopped"]


def test_only_eligible_plans_fetch_one_public_quote_per_day_and_code(db, fetch):
    run_id = _archive(db, closed=["000002"], broken=["000003"])
    _archive(db, missing="broken")  # A later broken refresh does not hide the complete preferred pools.
    _archive(db, LATER)
    _plan(db)
    _plan(db, choice="no")  # A redo of the same card is one request.
    _plan(db, "000002")
    _plan(db, "000003")
    _plan(db, "000004", mode="replay")
    _plan(db, "000005", choice="skip")
    _plan(db, "000006", revealed=run_id)
    _plan(db, "000007", day=LATER)
    _plan(db, "000008", choice="no")
    _plan(db, "000009", price=None)
    _plan(db, "000010", price=990)
    _plan(db, "000010", price=980)  # A conflicting anchor cannot be silently chosen.
    fetch.side_effect = [_quote(), _quote(source="tencent")]
    assert _run(db, DAY, DAY) == (2, 2, 0, False)
    assert fetch.call_args_list == [call(code, DAY, count=1, require_symbol=True) for code in ("000001", "000008")]
    saved = _saved(db)
    assert set(saved) == {("000001", DAY), ("000008", DAY)}
    assert saved["000008", DAY][0] == "tencent" and saved["000001", DAY][2] == _quote()["rows"][0]
    assert "private" not in str(saved)
    fetch.reset_mock()
    assert _run(db) == (0, 0, 0, False)
    assert _saved(db) == saved
    fetch.assert_not_called()


@pytest.mark.parametrize("missing", ["closed", "broken", "both"])
def test_no_quote_if_either_pool_or_the_session_itself_is_missing(db, fetch, missing):
    _plan(db)
    if missing != "both":
        _archive(db, missing=missing)
    _archive(db, LATER)
    assert _run(db, DAY, LATER) == (0, 0, 0, False)
    fetch.assert_not_called()


def test_same_code_across_days_is_checked_against_each_card_price(db, fetch):
    _archive(db)
    _archive(db, LATER)
    _plan(db)
    _plan(db, day=LATER, price=1010)
    fetch.side_effect = [_quote(), _quote(LATER, pre_close_fen=1010)]
    assert _run(db, LATER, DAY) == (2, 2, 0, False)
    assert fetch.call_args_list == [call("000001", day, count=1, require_symbol=True) for day in (DAY, LATER)]


@pytest.mark.parametrize("history", [
    _quote(source="sina"), _quote(source="other"), _quote(PRIOR), _quote(LATER), _quote(code="000002"),
    _quote(pre_close_fen=999), _quote(pre_close_fen=None), _quote(volume_shares=None), _quote(volume_shares=0),
    _quote(high_fen=980), _quote(close_fen=0), {"source": "eastmoney", "rows": []},
    {"source": "eastmoney", "rows": _quote(PRIOR)["rows"] + _quote()["rows"]},
])
def test_discard_unverified_data_without_blocking_a_later_retry(db, fetch, history):
    _archive(db)
    _plan(db)
    fetch.side_effect = [history, _quote()]
    assert _run(db) == (1, 0, 1, False)
    assert not _saved(db)
    assert _run(db) == (1, 1, 0, False)


def test_429_stops_the_batch_and_does_not_retry_fallbacks(db, fetch):
    _archive(db)
    for code in ("000001", "000002", "000003"):
        _plan(db, code)
    fetch.side_effect = [_quote(), RateLimited("60")]
    assert _run(db) == (3, 1, 1, True)
    assert fetch.call_count == 2 and set(_saved(db)) == {("000001", DAY)}


def test_only_five_consecutive_failures_stop_the_batch(db, fetch):
    _archive(db)
    for i in range(1, 12):
        _plan(db, f"{i:06}")
    fetch.side_effect = [ValueError("offline")] * 4 + [_quote()] + [_quote(source="sina")] * 5
    assert _run(db) == (11, 1, 9, True)
    assert fetch.call_count == 10 and set(_saved(db)) == {("000005", DAY)}


def test_a_concurrent_writer_wins_and_its_immutable_quote_is_never_replaced(db, fetch):
    _archive(db)
    _plan(db)

    def race(code, day, count, require_symbol):
        with db.session_scope() as session:
            session.add(Bar(code=code, trade_date=day, source="tencent",
                            detail=json.dumps(_quote(close_fen=999)["rows"][0])))
        return _quote()

    fetch.side_effect = race
    assert _run(db) == (1, 0, 1, False)
    stored = _saved(db)["000001", DAY]
    assert stored[0] == "tencent" and stored[2]["close_fen"] == 999
    assert _run(db) == (0, 0, 0, False) and fetch.call_count == 1
