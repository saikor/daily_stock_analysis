"""Retrospective comparisons must preserve unknowns, session boundaries and original membership."""

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.repositories import board_archive as repo
from src.services import board_insights as insights
from src.storage import Base


DATES = [f"2026-12-{day:02}" for day in (7, 8, 9, 10, 11, 14, 15)]
A, B, C, D = "000001", "000002", "000003", "000004"


def _stock(code, *, streak=1, first="10:00:00", price=11000, pool="closed"):
    return {
        "code": code, "pool": pool, "name": f"样本{code}", "first_seal": first,
        "price_fen": price, "streak": streak if pool == "closed" else None, "break_count": 0,
    }


def _theme(*codes, theme_id="demo", complete=True):
    return {"id": theme_id, "name": "机器人", "expected": len(codes), "complete": complete,
            "members": [{"code": code, "name": "样本"} for code in codes]}


def _tag(code, *tags):
    return {"kind": "attribution", "code": code, "themes": list(tags)}


def _run(run_id, stocks, *, tags=(), themes=(), source="eastmoney", backfill=False):
    return {
        "id": run_id, "stocks": stocks, "themes": themes, "items": tags,
        "closed": sum(s["pool"] == "closed" for s in stocks),
        "broken": sum(s["pool"] == "broken" for s in stocks),
        "is_backfill": backfill, "sources": {"closed": {"source": source}},
    }


def _bars(yesterday, close):
    closes = [10000] * 5 + [yesterday, close]
    return [
        {"date": day, "close_fen": price, "pre_close_fen": closes[i - 1] if i else None, "source": "test"}
        for i, (day, price) in enumerate(zip(DATES, closes))
    ]


@pytest.fixture
def scene():
    # Prior five-session gains A +10%, B 0%, C +0.01%. Today's returns must have no weight.
    quotes = {A: _bars(11000, 12100), B: _bars(10000, 11000), C: _bars(10001, 11001)}
    yesterday = _run(6, [_stock(A)], tags=[_tag(A, "机器人")])
    today = _run(7, [
        _stock(A, streak=2, first="09:32:00", price=12100),
        _stock(B), _stock(C, first="10:01:00", price=11001),
    ], tags=[_tag(A, "机器人"), _tag(B, "机器人"), _tag(C, "机器人")], themes=[_theme(A, B, C)])
    return [None] * 5 + [yesterday, today], quotes


def _group(result, key="mdemo"):
    return next(g for g in result["groups"] if g["key"] == key)


def _labels(group):
    return {code: role["label"] for code, role in group["roles"].items()}


@pytest.mark.parametrize("pool", ["closed", "broken"])
def test_legacy_frozen_pool_conflict_is_visible_without_rewriting_archive(scene, pool):
    from copy import deepcopy

    runs, quotes = scene
    run = runs[-1]
    run["trade_date"] = DATES[-1]
    stock = run["stocks"][0]
    stock["pool"] = pool
    stock["closing_quote"] = dict(name=stock["name"], source="tencent",
                                  quote_at=DATES[-1] + "T16:14:30+08:00", close_fen=stock["price_fen"],
                                  limit_up_fen=stock["price_fen"] + (pool == "closed"))
    run.update(closed=3 - (pool == "broken"), broken=int(pool == "broken"))
    original = deepcopy(runs)
    result = insights.analyze(runs, quotes, DATES)
    group = _group(result)
    assert result["stocks"][A]["trail"][-1] == "池价冲突"
    assert group["roles"][A]["label"] == "池价冲突" and A not in group["earliest"]
    assert not any(g["roles"].get(B, {}).get("leader") == A for g in result["groups"])
    if pool == "broken":
        assert group["broken"] is None
    else:
        assert group["counts"][-1] is None
    assert runs == original


def test_previous_conflict_is_not_used_as_verified_yesterday_seal(scene):
    runs, quotes = scene
    previous = runs[-2]
    previous["trade_date"] = DATES[-2]
    stock = previous["stocks"][0]
    stock["closing_quote"] = dict(name=stock["name"], source="tencent", quote_at=DATES[-2] + "T16:00:00+08:00",
                                  close_fen=stock["price_fen"], limit_up_fen=stock["price_fen"] + 1)
    group = _group(insights.analyze(runs, quotes, DATES), "r机器人")
    assert group["yesterday"] == []
    assert group["roles"][B]["label"] != "补涨候选"


def test_prior_five_days_exact_threshold_and_no_recent_or_future_returns(scene):
    runs, quotes = scene
    quotes[B].append({"date": "2026-12-16", "close_fen": 99999, "source": "future"})
    result = insights.analyze(runs, quotes, DATES)
    group = _group(result)
    assert group["counts"] == [None] * 6 + [3]
    assert group["firsts"] == 2 and group["earliest"] == [A]
    assert _labels(group) == {A: "龙头候选", B: "补涨候选", C: "后封首板"}
    assert group["roles"][B]["gap_pp"] == 10 and group["roles"][B]["leader"] == A
    assert group["roles"][C]["gap_pp"] == pytest.approx(9.99)
    assert result["stocks"][B]["bars"][-1]["date"] == DATES[-1]
    # A provider's reason string and a same-named constituent list have different semantics.
    tags = _group(result, "r机器人")
    assert tags["counts"][-2:] == [1, 3]
    assert not any("候选" in label for label in _labels(tags).values())


@pytest.mark.parametrize("damage", ["missing_day", "missing_reference", "ex_right", "other_source"])
def test_interrupted_or_incomparable_returns_do_not_create_a_laggard(scene, damage):
    runs, quotes = scene
    if damage == "missing_day":
        quotes[B].pop(2)
    elif damage == "missing_reference":
        quotes[B][2]["pre_close_fen"] = None
    elif damage == "ex_right":
        quotes[B][2]["pre_close_fen"] = 9700
    else:
        quotes[B][2]["source"] = "alternate"
    role = _group(insights.analyze(runs, quotes, DATES))["roles"][B]
    assert role["label"] == "后封首板" and role["gap_pp"] is None


def test_a_missing_yesterday_cannot_be_bridged_by_an_older_front_runner(scene):
    runs, quotes = scene
    runs[-3], runs[-2] = runs[-2], None
    result = insights.analyze(runs, quotes, DATES)
    assert result["run_ids"][-3:] == [6, None, 7]
    assert result["stocks"][A]["trail"][-2] == "未知"
    assert _group(result)["roles"][B]["label"] == "后封首板"
    assert _group(result, "r机器人")["counts"][-3:] == [1, None, 3]
    assert _group(result, "r机器人")["stage"] == "缺少可比记录"


def test_quote_window_can_be_longer_than_the_relevant_archive_list(scene):
    runs, quotes = scene
    result = insights.analyze(runs[-2:], quotes, DATES)
    assert result["dates"] == DATES[-2:]
    assert _group(result)["roles"][B]["label"] == "补涨候选"


def test_yesterdays_leader_snapshot_must_match_its_daily_close(scene):
    runs, quotes = scene
    runs[-2]["stocks"][0]["price_fen"] = 10999
    role = _group(insights.analyze(runs, quotes, DATES))["roles"][B]
    assert role["label"] == "后封首板" and role["gap_pp"] is None


def test_rounding_a_subthreshold_gap_for_display_does_not_promote_it(scene):
    runs, quotes = scene
    for bar in quotes[B]:
        bar["close_fen"] *= 3
        if bar["pre_close_fen"] is not None:
            bar["pre_close_fen"] *= 3
    quotes[B][-2]["close_fen"] = quotes[B][-1]["pre_close_fen"] = 30001
    quotes[B][-1]["close_fen"] = runs[-1]["stocks"][1]["price_fen"] = 33001
    role = _group(insights.analyze(runs, quotes, DATES))["roles"][B]
    assert role["label"] == "后封首板" and 9.995 < role["gap_pp"] < 10
    assert "不足 10" in role["basis"]


def test_tied_front_runners_remain_tied_and_suppress_laggard_inference(scene):
    runs, quotes = scene
    today = runs[-1]
    today["stocks"].append(_stock(D, streak=2, first="09:32:00", price=12100))
    today.update(closed=4, themes=[_theme(A, B, C, D)])
    quotes[D] = _bars(11000, 12100)
    group = _group(insights.analyze(runs, quotes, DATES))
    assert set(group["earliest"]) == {A, D}
    labels = _labels(group)
    assert labels[A] == labels[D] == "并列龙头候选"
    assert "补涨候选" not in labels.values()


@pytest.mark.parametrize("damage", ["simultaneous", "different_bucket", "missing_reference", "st", "missing_streak",
                                    "missing_first", "different_close", "missing_today"])
def test_no_leadership_without_two_later_comparable_seals(scene, damage):
    runs, quotes = scene
    stock = runs[-1]["stocks"][1]
    if damage == "simultaneous":
        stock["first_seal"] = "09:32:00"
    elif damage == "different_bucket":
        stock["price_fen"] = quotes[B][-1]["close_fen"] = 12000
    elif damage == "missing_reference":
        quotes[B][-1]["pre_close_fen"] = None
    elif damage == "st":
        stock["name"] = "*ST样本"
    elif damage == "missing_streak":
        stock["streak"] = None
    elif damage == "missing_first":
        stock["first_seal"] = None
    elif damage == "different_close":
        stock["price_fen"] -= 1
    else:
        quotes[B].pop()
    result = insights.analyze(runs, quotes, DATES)
    assert not any("候选" in label for label in _labels(_group(result)).values())
    if damage in ("different_close", "missing_today"):
        assert result["stocks"][B]["price_status"] == ("mismatch" if damage == "different_close" else "missing")
        assert not result["stocks"][B]["bars"]


def test_distinguish_exact_tags_from_constituents_and_exclude_broken_and_announcement_tags():
    stocks = [_stock(A), _stock(B), _stock(C, pool="broken")]
    tags = [
        _tag(A, "机器人", "机器人"), _tag(A, "机器人"), _tag(B, "人形机器人"), _tag(C, "机器人"),
        {**_tag(B, "机器人"), "kind": "announcement"},
    ]
    run = _run(7, stocks, tags=tags, themes=[_theme(A, B, C)])
    result = insights.analyze([run], {}, DATES)
    assert _group(result, "r机器人")["counts"] == [1]
    assert _group(result, "r人形机器人")["counts"] == [1]
    assert _group(result, "r机器人")["broken"] is None
    assert _group(result)["counts"] == [2]
    assert _group(result)["broken"] == 1
    assert _labels(_group(result))[C] == "炸板未封"


@pytest.mark.parametrize("partial", [False, True])
def test_yesterdays_large_tag_is_retained_on_disappearance_only_known_zero_means_cooling(partial):
    old = _run(6, [_stock(A), _stock(B), _stock(C)], source="ths", tags=[
        _tag(A, "退潮组", "小组"), _tag(B, "退潮组", "小组"), _tag(C, "退潮组"),
    ])
    new = _run(7, [_stock(A, pool="broken"), _stock(B, streak=None)], tags=[] if partial else [_tag(B, "其他")])
    if partial:
        new["broken"] = None
        new["stocks"] = [_stock(B, streak=None)]
    result = insights.analyze([old, new], {}, DATES)
    assert result["mixed_sources"] is True
    assert "r小组" not in {g["key"] for g in result["groups"]}
    group = _group(result, "r退潮组")
    assert group["counts"] == [3, None if partial else 0]
    assert group["stage"] == ("缺少可比记录" if partial else "退潮观察")
    assert group["firsts"] == (None if partial else 0)
    outcomes = {s["code"]: s["outcome"] for s in group["yesterday"]}
    assert outcomes == {A: "未知" if partial else "未封", B: "封板", C: "未知" if partial else "未入池"}


def test_no_backcasting_member_lists_and_no_comparison_of_different_ids(scene):
    runs, quotes = scene
    runs[-4] = _run(4, [_stock(A)], themes=[_theme(A)], backfill=True)
    runs[-3] = _run(5, [_stock(A)], themes=[_theme(A, theme_id="different")])
    runs[-2]["themes"] = [_theme(B, C)]
    group = _group(insights.analyze(runs, quotes, DATES))
    assert group["counts"][-4:] == [None, None, 0, 3]
    assert not group["yesterday"]
    assert group["stage"] == "扩散"


@pytest.mark.parametrize("incomplete", ["count_mismatch", "partial", "backfill"])
def test_unverified_current_theme_suppresses_all_computed_roles(scene, incomplete):
    runs, quotes = scene
    if incomplete == "count_mismatch":
        runs[-1]["themes"][0]["expected"] += 1
    elif incomplete == "partial":
        runs[-1]["themes"][0]["complete"] = False
    else:
        runs[-1]["is_backfill"] = True
    group = _group(insights.analyze(runs, quotes, DATES))
    assert group["counts"][-1] is None and group["firsts"] is None and group["broken"] is None
    assert not any("候选" in label for label in _labels(group).values())


def test_startup_requires_both_quiet_sessions_not_missing_data(scene):
    runs, quotes = scene
    runs[-3] = _run(5, [])
    assert _group(insights.analyze(runs, quotes, DATES), "r机器人")["stage"] == "启动观察"
    runs[-3]["closed"] = None
    assert _group(insights.analyze(runs, quotes, DATES), "r机器人")["stage"] != "启动观察"


def test_unavailable_calendar_keeps_only_selected_snapshot(scene, monkeypatch):
    runs, _ = scene
    current = dict(runs[-1], trade_date=DATES[-1])

    def missing_calendar(*args):
        raise insights.SentimentCalendarUnavailable()

    monkeypatch.setattr(insights, "trading_sessions", missing_calendar)
    result = insights.build(SimpleNamespace(scalars=lambda query: []), current)
    assert result["dates"] == [DATES[-1]] and result["run_ids"] == [7]
    assert not result["coverage_trend"]["calendar_ok"]
    assert len(result["coverage_trend"]["days"]) == 1
    assert _group(result)["stage"] == "缺少可比记录"


def test_build_uses_preferred_prior_revisions_and_the_selected_current_version(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in (
        repo.Run, repo.Stock, repo.Member, repo.Theme, repo.Evidence, repo.Link, repo.Bar)])
    db = SimpleNamespace(session_scope=sessionmaker(bind=engine).begin)
    yesterday, today = [date.fromisoformat(d) for d in DATES[-2:]]
    monkeypatch.setattr(insights, "trading_sessions", lambda *a: [yesterday, today])

    def save(day, code, hour, partial=False):
        observed = datetime.fromisoformat(f"{day}T{hour}:00:00+08:00")
        sources = {"closed": {"status": "ok"}, "broken": {"status": "unavailable" if partial else "ok"}}
        return repo.save(db, day, observed, sources, [_stock(code)], [_theme(code)], [])["id"]

    try:
        first = save(yesterday, A, 16)
        save(yesterday, B, 19, partial=True)
        selected = save(today, A, 16)
        save(today, C, 19)
        with db.session_scope() as session:
            result = insights.build(session, repo.detail(session, selected))
        assert result["run_ids"] == [first, selected]
        assert result["dates"] == DATES[-2:]
        assert set(result["stocks"]) == {A}
    finally:
        engine.dispose()
