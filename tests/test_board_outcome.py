"""Offline examples for next-session evidence and first-attempt practice statistics."""

from copy import deepcopy

import pytest

from src.services.board_outcome import evaluate, pool_conflict, summarize


CARD = {"code": "000001", "trade_date": "2026-12-11", "next_date": "2026-12-14", "price_fen": 1000, "streak": 2}
BAR = {"date": CARD["next_date"], "pre_close_fen": 1000, "open_fen": 975, "high_fen": 1100,
       "low_fen": 960, "close_fen": 1100, "volume_shares": 10000, "source": "tencent"}
CLOSED = {"code": CARD["code"], "pool": "closed", "price_fen": 1100,
          "streak": 3, "first_seal": "09:45:00", "break_count": 0}
BROKEN = {**CLOSED, "pool": "broken", "price_fen": 990, "streak": None, "break_count": 2}


def _target(*rows):
    return {
        "trade_date": CARD["next_date"], "stocks": list(rows),
        "closed": sum(row["pool"] == "closed" for row in rows),
        "broken": sum(row["pool"] == "broken" for row in rows),
        "sources": {"closed": {"status": "ok", "source": "eastmoney"},
                    "broken": {"status": "ok", "source": "ths"}},
    }


def _frozen(stock, **patch):
    return dict(stock, name="样本", closing_quote=dict(
        source="tencent", name="样本", quote_at=CARD["next_date"] + "T16:14:30+08:00",
        close_fen=stock["price_fen"], limit_up_fen=1100, **patch))


@pytest.mark.parametrize(("stock", "conflict"), [
    (CLOSED, False), (BROKEN, False), (dict(BROKEN, price_fen=1100), True),
    (dict(CLOSED, price_fen=1099), True), (dict(CLOSED, price_fen=1101), True),
])
def test_frozen_limit_comparison_is_exact_and_keeps_original_inputs(stock, conflict):
    stock = _frozen(stock)
    original = deepcopy(stock)
    issue = pool_conflict(stock, CARD["next_date"])
    assert bool(issue) == conflict and stock == original
    if issue:
        assert issue["pool"] == stock["pool"] and issue["price_fen"] == stock["price_fen"]


@pytest.mark.parametrize("patch", [
    {"source": "eastmoney"}, {"name": "另一股"}, {"close_fen": 1099},
    {"limit_up_fen": 0}, {"limit_up_fen": True}, {"limit_up_fen": "1100"},
    {"quote_at": "bad"}, {"quote_at": "2026-12-14T16:14:30"},
    {"quote_at": "2026-12-11T16:14:30+08:00"}, {"quote_at": "2026-12-14T14:59:59+08:00"},
    {"quote_at": "2026-12-14T16:40:01+08:00"},
])
def test_unverified_quotes_do_not_establish_a_semantic_conflict(patch):
    stock = _frozen(dict(BROKEN, price_fen=1100))
    stock["closing_quote"].update(patch)
    assert pool_conflict(stock, CARD["next_date"], "2026-12-14T16:40:00+08:00") is None


def test_conflict_blocks_seal_grading_even_without_daily_bar_and_is_stock_scoped():
    stock = _frozen(dict(BROKEN, price_fen=1100))
    other = dict(BROKEN, code="000002")
    target = _target(stock, other)
    original = deepcopy(target)
    for bar in (None, BAR):
        result = evaluate(CARD, target, bar)
        assert result["status"] == "unknown" and "池价冲突" in result["reason"]
        assert result["close_pct"] is None and result["first_seal"] == stock["first_seal"]
    assert evaluate(dict(CARD, code="000002"), target, None)["status"] == "broken"
    assert target == original


def test_friday_to_monday_seal_uses_two_verified_prices_and_preserves_zero():
    inputs = (CARD, _target(CLOSED), BAR)
    original = deepcopy(inputs)
    result = evaluate(*inputs)
    assert inputs == original
    assert result.pop("reason")
    assert result == {
        "status": "promoted", "source": "eastmoney", "streak": 3, "first_seal": "09:45:00", "break_count": 0,
        "open_pct": -2.5, "high_pct": 10.0, "close_pct": 10.0, "one_price": False, "tradability": "unknown",
    }


def test_single_price_proves_neither_access_nor_a_fill():
    bar = dict(BAR, open_fen=1100, low_fen=1100)
    result = evaluate(CARD, _target(CLOSED), bar)
    assert result["one_price"] is True and result["tradability"] == "unknown"
    result = evaluate(CARD, _target(CLOSED), None)
    assert result["status"] == "promoted" and result["one_price"] is None
    assert result["open_pct"] is result["high_pct"] is result["close_pct"] is None


def test_broken_pool_proves_a_failed_seal_even_without_a_daily_bar():
    target = _target(BROKEN)
    assert evaluate(CARD, target, None)["status"] == "broken"
    result = evaluate(CARD, target, dict(BAR, close_fen=990))
    assert result["status"] == "broken" and result["source"] == "ths"
    assert result["streak"] is None and result["break_count"] == 2
    assert result["high_pct"] == 10 and result["close_pct"] == -1


@pytest.mark.parametrize(("prior", "following"), [(None, 3), (2, None), (0, 1), (True, 2), (2, 2), (2, 4)])
def test_only_exact_positive_consecutive_streaks_establish_promotion(prior, following):
    result = evaluate(dict(CARD, streak=prior), _target(dict(CLOSED, streak=following)), BAR)
    assert result["status"] == "unknown" and result["streak"] is None
    assert "连板数" in result["reason"]


@pytest.mark.parametrize("next_date", [None, CARD["trade_date"], "2026-12-10", "2026-12-15"])
def test_never_replace_a_missing_target_with_a_different_session(next_date):
    assert evaluate(dict(CARD, next_date=next_date), _target(CLOSED), BAR)["status"] == "unknown"
    assert evaluate(CARD, None, BAR)["status"] == "unknown"


def test_raw_and_archive_deduplicated_pool_conflicts_are_unknown():
    assert evaluate(CARD, _target(CLOSED, BROKEN), BAR)["status"] == "unknown"
    target = _target(CLOSED)
    target["broken"] = None
    target["sources"]["broken"].update(status="conflict", overlap=[CARD["code"]])
    assert evaluate(CARD, target, BAR)["status"] == "unknown"
    target["sources"]["broken"]["overlap"] = ["000002"]
    assert evaluate(CARD, target, BAR)["status"] == "promoted"


@pytest.mark.parametrize(("stock", "bar"), [
    (dict(CLOSED, price_fen=1099), BAR),
    (CLOSED, dict(BAR, high_fen=1101)),
    (CLOSED, dict(BAR, volume_shares=0)),
    (dict(BROKEN, streak=3), None),
    (BROKEN, dict(BAR, close_fen=990, high_fen=990)),
])
def test_conflicting_closing_prices_or_board_evidence_are_not_gradable(stock, bar):
    result = evaluate(CARD, _target(stock), bar)
    assert result["status"] == "unknown" and result["close_pct"] is None


@pytest.mark.parametrize("reference", [None, 0, 995])
def test_unverified_previous_close_suppresses_returns_without_erasing_a_verified_seal(reference):
    result = evaluate(CARD, _target(CLOSED), dict(BAR, pre_close_fen=reference))
    assert result["status"] == "promoted"
    assert result["open_pct"] is result["high_pct"] is result["close_pct"] is None
    assert "昨收" in result["reason"]


def test_pool_without_a_price_and_unrelated_daily_bars_never_supply_returns():
    result = evaluate(CARD, _target(dict(CLOSED, price_fen=None, break_count=None)), BAR)
    assert result["status"] == "promoted" and result["break_count"] is None
    assert result["close_pct"] is None
    for other in (dict(BAR, code="000002"), dict(BAR, date=CARD["trade_date"])):
        assert evaluate(CARD, _target(CLOSED), other)["open_pct"] is None


def test_not_in_either_pool_requires_positive_trading_evidence_and_two_complete_pools():
    bar = dict(BAR, close_fen=1000, high_fen=1005)
    target = _target(dict(CLOSED, code="000002"))
    result = evaluate(CARD, target, bar)
    assert result["status"] == "not_closed" and result["close_pct"] == 0
    assert result["source"] == "tencent" and result["break_count"] is None
    assert evaluate(CARD, _target(), bar)["status"] == "not_closed"
    target["closed"] = 2
    assert evaluate(CARD, target, bar)["status"] == "unknown"
    for pool in ("closed", "broken"):
        missing = _target()
        missing[pool] = None
        assert evaluate(CARD, missing, bar)["status"] == "unknown"
        missing = _target()
        missing["sources"][pool]["status"] = "partial"
        assert evaluate(CARD, missing, bar)["status"] == "unknown"


@pytest.mark.parametrize("bar", [
    None, dict(BAR, date=CARD["trade_date"]), dict(BAR, code="000002"), dict(BAR, open_fen=1234),
    dict(BAR, volume_shares=None), dict(BAR, volume_shares=0), dict(BAR, pre_close_fen=999), dict(BAR, source=None),
])
def test_absence_is_not_evidence_of_failure_without_a_reliable_trade(bar):
    assert evaluate(CARD, _target(), bar)["status"] == "unknown"


def _attempt(i, code, call, status, **extra):
    return {
        "id": i, "code": code, "trade_date": CARD["trade_date"], "mode": "plan", "call": call,
        "outcome": {"status": status} if status else None, "streak": 2, "theme": "机器人", "role": "前排",
        "market": "收缩", "acceleration": "未加速", "tag": "", **extra,
    }


def test_global_first_call_wins_across_modes_even_after_skips_or_pending_calls():
    attempts = [
        _attempt(1, "000001", "skip", None),
        _attempt(2, "000001", "yes", "promoted", mode="replay"),
        _attempt(3, "000002", "no", None),
        _attempt(4, "000002", "no", "broken", mode="replay"),
        _attempt(5, "000003", "no", "unknown", streak=None),
        _attempt(6, "000004", "yes", "promoted"),
        _attempt(7, "000005", "no", "broken"),
        _attempt(8, "000006", "yes", "not_closed", tag="高估承接"),
        _attempt(9, "000007", "no", "promoted", tag="看弱", mode="replay"),
        _attempt(10, "000007", "yes", "promoted"),
        _attempt(11, "000001", "no", "not_closed", trade_date="2026-12-14", mode="replay", theme="算力"),
    ][::-1]
    original = deepcopy(attempts)
    stats = summarize(attempts)
    assert attempts == original
    assert stats["overall"] == {
        "total": 11, "unique": 8, "skip": 1, "pending": 1, "unknown": 1,
        "graded": 5, "correct": 3, "wrong": 2, "repeats": 3,
    }
    plan, replay = stats["by_mode"]["plan"], stats["by_mode"]["replay"]
    assert plan["graded"] == 3 and plan["repeats"] == 1 and plan["correct"] == 2
    assert replay["graded"] == 2 and replay["repeats"] == 2 and replay["wrong"] == 1
    groups = stats["groups"]
    assert groups["tag"]["高估承接"]["wrong"] == groups["tag"]["看弱"]["wrong"] == 1
    assert groups["tag"]["未标记"]["wrong"] == 0
    assert groups["theme"]["算力"]["correct"] == 1
    assert groups["streak"]["未知"]["unknown"] == 1 and groups["streak"]["2"]["graded"] == 5
    assert groups["role"]["前排"] == groups["acceleration"]["未加速"] == groups["market"]["收缩"] == stats["overall"]
    for breakdown in (stats["by_mode"], *groups.values()):
        for metric, value in stats["overall"].items():
            assert sum(counts[metric] for counts in breakdown.values()) == value


def test_empty_summary_and_resolved_skip_preserve_denominators():
    empty = summarize([])
    assert empty["by_mode"]["plan"] == empty["by_mode"]["replay"] == empty["overall"]
    assert not any(empty["overall"].values()) and not any(empty["groups"].values())
    resolved = summarize([_attempt(1, "000001", "skip", "promoted")])["overall"]
    assert resolved["skip"] == resolved["unique"] == 1 and resolved["graded"] == 0
