"""Point-in-time role reconstruction, with no cross-session substitution."""
from datetime import date, datetime

import pytest

from src.services import board_replay as replay

DAYS = [date(2026, 12, day) for day in (7, 8, 9, 10, 11, 14, 15)]
A, B, C = "000001", "000002", "000003"


def _batch(i, day, *, codes=(A, B, C), backfill=False):
    return dict(
        id=i, trade_date=str(day), observed_at=f"{day}T16:40:00+08:00", is_backfill=backfill, quality="complete",
        closed=len(codes), broken=0, theme_count=1, attributed_count=0,
        stocks=[dict(code=c, name=c, first_seal=f"09:3{n}:00", last_seal=None, break_count=0, pool="closed",
                     price_fen=12100 if c == A else 11000, streak=2 if c == A else 1) for n, c in enumerate(codes)],
        sources={p: {"status": "ok", "source": "demo"} for p in ("broken", "closed")},
        items=[],
        themes=[dict(id="theme", name="同名", complete=True, expected=len(codes),
                     members=[dict(code=c) for c in codes])],
    )


def _bar(day, price, ref):
    return dict(date=str(day), close_fen=price, pre_close_fen=ref, source="demo", open_fen=price,
                low_fen=price, high_fen=price, volume_shares=100, observed_at=f"{day}T16:00:00+08:00")


def demo():
    previous = _batch(1, DAYS[-2], codes=(A,))
    previous["stocks"][0].update(price_fen=11000, streak=1)
    current = _batch(2, DAYS[-1])
    future = _batch(3, date(2026, 12, 16))
    future["stocks"][0].update(streak=3)
    versions = [previous, current, future]
    prices = {}
    for c in (A, B, C):
        closes = [10000] * 5 + ([11000, 12100] if c == A else [10000, 11000])
        prices[c] = [_bar(day, p, closes[max(0, i - 1)]) for i, (day, p) in enumerate(zip(DAYS, closes))]
    return versions, prices


@pytest.fixture
def scene(monkeypatch):
    versions, prices = demo()
    monkeypatch.setattr(replay.repo, "history", lambda s, day, limit: [
        v for v in versions if v["trade_date"] == str(day)])
    monkeypatch.setattr(replay.repo, "detail", lambda s, i: next(v for v in versions if v["id"] == i))
    monkeypatch.setattr(replay.repo, "daily_bars", lambda s, codes, days: {
        c: [b for b in prices[c] if date.fromisoformat(b["date"]) in days] for c in codes})
    monkeypatch.setattr(replay, "trading_sessions", lambda start, end: DAYS)
    monkeypatch.setattr(replay, "get_next_trading_date", lambda m, d: date(2026, 12, 16))
    monkeypatch.setattr(replay, "get_market_now", lambda m: datetime.fromisoformat("2026-12-17T10:00:00+08:00"))
    return versions, prices


def test_roles_follow_daily_membership_and_keep_tags_separate(scene):
    versions, prices = scene
    current = versions[1]
    current["items"] = [
        dict(code=A, kind="attribution", themes=["同名"], first_seen_at=current["observed_at"]),
        dict(code=B, kind="announcement", title="later", first_seen_at="2026-12-15T16:40:01+08:00"),
        dict(code=C, kind="announcement", title="future", first_seen_at=current["observed_at"],
             published_at="2026-12-16T10:00:00+08:00"),
    ]
    frames = replay.evidence(None, current)["frames"]
    assert [f["id"] for f in frames] == [None, None, None, 1, 2]
    assert set(frames[-2]["groups"]["mtheme"]["roles"]) == {A}
    assert not frames[-1]["stocks"][B]["evidence"] and not frames[-1]["stocks"][C]["evidence"]
    groups = frames[-1]["groups"]
    assert groups["r同名"]["roles"][A]["label"] == "最早首封"
    assert groups["mtheme"]["roles"][A]["label"] == "龙头候选"
    assert groups["mtheme"]["roles"][B]["label"] == "补涨候选"
    assert groups["mtheme"]["roles"][B]["gap_pp"] == 10


@pytest.mark.parametrize("damage", ["later_bar", "later_reference", "incomplete", "missing_session", "backfill"])
def test_do_not_infer_follower_from_incomplete_evidence(scene, damage):
    versions, prices = scene
    prior, current, _ = versions
    if damage == "later_bar":
        prices[B][1]["observed_at"] = "2026-12-15T16:41:00+08:00"
    elif damage == "later_reference":
        prices[B][2]["reference_observed_at"] = "2026-12-15T16:41:00+08:00"
    elif damage == "incomplete":
        current["themes"][0]["expected"] = 4
    elif damage == "missing_session":
        versions.remove(prior)
    else:
        prior["is_backfill"] = True
    frames = replay.evidence(None, current)["frames"]
    assert frames[-1]["groups"]["mtheme"]["roles"][B]["label"] != "补涨候选"
    if damage in ("missing_session", "backfill"):
        assert frames[-2]["id"] is None


def test_snapshot_only_available_in_that_revision(scene):
    versions, prices = scene
    current = versions[1]
    stock = current["stocks"][0]
    last = prices[A].pop()
    stock["closing_quote"] = dict(last, quote_at=current["observed_at"])
    assert replay.evidence(None, current)["frames"][-1]["stocks"][A]["price_status"] == "ok"
    stock["closing_quote"]["quote_at"] = "2026-12-15T16:42:00+08:00"
    assert replay.evidence(None, current)["frames"][-1]["stocks"][A]["price_status"] == "missing"


def test_front_breaks_while_follower_promotes(scene):
    versions, _ = scene
    _, current, target = versions
    target.update(closed=2, broken=1)
    target["stocks"][0].update(pool="broken", streak=None)
    target["stocks"][1].update(streak=2)
    before = replay.evidence(None, current)
    roles = before["frames"][-1]["groups"]["mtheme"]["roles"]
    result = replay.answer(None, current)["outcomes"]
    assert (roles[A]["label"], result[A]["status"]) == ("龙头候选", "broken")
    assert (roles[B]["label"], result[B]["status"]) == ("补涨候选", "promoted")
    assert result[C]["status"] == "unknown"  # reported seal without a matching streak
    assert replay.evidence(None, current) == before


def test_next_session_can_distinguish_promotion_failure_and_incomplete_quotes(scene):
    versions, prices = scene
    _, current, target = versions
    target["closed"], target["broken"] = 1, 1
    target["stocks"][1].update(pool="broken", streak=None)
    target["stocks"].pop()
    result = replay.answer(None, current)["outcomes"]
    assert [result[c]["status"] for c in (A, B, C)] == ["promoted", "broken", "unknown"]
    prices[C].append(_bar(date(2026, 12, 16), 10300, 11000))
    assert replay.answer(None, current)["outcomes"][C]["status"] == "not_closed"
    prices[C][-1]["observed_at"] = "2026-12-17T09:00:00+08:00"
    assert replay.answer(None, current)["outcomes"][C]["status"] == "unknown"


def test_reveal_never_substitutes_a_later_session_or_backfill(scene, monkeypatch):
    versions, _ = scene
    _, current, target = versions
    versions.append(_batch(4, date(2026, 12, 17)))
    monkeypatch.setattr(replay, "get_market_now", lambda m: datetime.fromisoformat("2026-12-16T15:29:59+08:00"))
    assert "outcomes" not in replay.answer(None, current)
    monkeypatch.setattr(replay, "get_market_now", lambda m: datetime.fromisoformat("2026-12-17T22:00:00+08:00"))
    target["is_backfill"] = True
    assert "outcomes" not in replay.answer(None, current)
    assert not replay.evidence(None, target)["frames"]
    versions.remove(target)
    assert "outcomes" not in replay.answer(None, current)


def test_calendar_failure_limits_window_and_blocks_answer(scene, monkeypatch):
    current = scene[0][1]
    monkeypatch.setattr(replay, "trading_sessions", lambda *args: [])
    monkeypatch.setattr(replay, "get_next_trading_date", lambda *args: None)
    assert len(replay.evidence(None, current)["frames"]) == 1
    assert "outcomes" not in replay.answer(None, current)
