"""Closing snapshot boundaries and candidate evidence from the complete pipeline."""

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from data_provider import board_snapshot as provider
from src.services import board_archive, board_candidates, board_insights

NOW = datetime.fromisoformat("2026-12-17T16:40:00+08:00")
DAY = NOW.date()
DAYS = [date(2026, 12, d) for d in [10, 11, 14, 15, 16, 17]]


def _quote(code, patch=None):
    cols = [""] * 62
    fields = {1: "样本" + code, 2: code, 3: "12.10", 4: "11", 5: "11.1", 6: "1000", 30: "20261217153000",
              33: "12.10", 34: "11", 47: "12.10", 48: "9.90", 61: "GP-A"}
    for i, v in {**fields, **(patch or {})}.items():
        cols[i] = v
    return ('v_sh' + code + '="' + '~'.join(cols) + '";').encode("gb18030")


@pytest.mark.parametrize("patch", [
    {30: "20261216160000"}, {30: "20261217145959"}, {30: "20261217170100"}, {2: "600123"},
    {33: "11.5"}, {5: "bad"}, {6: "0"}, {4: "0"},
])
def test_undated_stale_and_invalid_snapshots_are_unusable(patch):
    assert not provider._parse(_quote("600000", patch), ["sh600000"], DAY, NOW)


def test_manual_batch_is_distinct_from_closing_quotes(monkeypatch):
    now = NOW.replace(hour=10)
    data = _quote("600000", {30: "20261217100000"})
    assert not provider._parse(data, ["sh600000"], DAY, now)
    monkeypatch.setattr(provider, "get_market_now", lambda _: now)
    response = SimpleNamespace(status_code=200, content=data)
    monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: response)
    row = provider.watch_quotes(["600000"], DAY)["600000"]
    assert row["price_fen"] == 1210 and "close_fen" not in row
    response.status_code = 429
    with pytest.raises(ValueError):
        provider.watch_quotes(["600000"], DAY)
    for codes in ([], ["600000"] * 21, ["600000,sz000001"]):
        with pytest.raises(ValueError, match="Invalid watch list"):
            provider.watch_quotes(codes, DAY)


def test_duplicate_quote_and_budget(monkeypatch):
    q = _quote("600000")
    assert not provider._parse(q + q, ["sh600000"], DAY, NOW)
    calls = []
    monkeypatch.setattr(provider, "sleep", lambda _: None)
    monkeypatch.setattr(provider, "get_market_now", lambda _: NOW)

    def fetch(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(status_code=429 if len(calls) == 2 else 200, content=q)

    monkeypatch.setattr(provider.requests, "get", fetch)
    stocks = [dict(code=str(600000 + i), price_fen=1210, pool="closed") for i in range(301)]
    audit = {}
    assert list(provider.closing_quotes(DAY, stocks, [], audit=audit)) == ["600000"]
    assert len(calls) == 2
    assert audit["http_requests"] == 2 and audit["valid_quotes"] == 1
    assert audit["requested_symbols"] == 301 and audit["http_status"] == 429


def _scenario(monkeypatch, patch=None):
    codes = ["600000", "600001", "600002"]
    body = b"".join(_quote(c, patch if c == codes[0] else None) for c in codes)
    monkeypatch.setattr(provider, "get_market_now", lambda _: NOW)
    monkeypatch.setattr(provider.requests, "get", lambda *a, **k: SimpleNamespace(status_code=200, content=body))
    monkeypatch.setattr(board_archive, "trading_sessions", lambda *a: DAYS)
    dates = list(map(str, DAYS))
    runs = []
    for i, d in enumerate(dates):
        stamp = d + "T16:40:00+08:00"
        stocks = [dict(code=c, name="样本" + c, price_fen=1210 if i == 5 else 1100, pool="closed",
                       streak=2 if i == 5 and j == 0 else 1, first_seal=f"09:{31 + j}:00", break_count=0,
                       amount_yuan=500000) for j, c in enumerate(codes if i == 5 else codes[:1])]
        runs.append(dict(id=i + 1, trade_date=d, observed_at=stamp, is_backfill=False, stocks=stocks,
                         closed=len(stocks), broken=0, sources={"closed": dict(status="ok", source="test")},
                         themes=[], items=[]))
    cur = runs[-1]
    cur["themes"] = [dict(id="a", name="测试", expected=3, complete=True, collected_at=NOW.isoformat(),
                          members=[dict(code=c) for c in codes])]
    cur["items"] = [dict(code=c, kind="attribution", source="同花顺", first_seen_at=NOW.isoformat(),
                         url="https://example.org", themes=["测试"]) for c in codes]
    board_archive._attach_quotes(DAY, cur["stocks"], cur["themes"])
    quotes = {c: [dict(date=d, observed_at=d + "T16:41:00+08:00", source="test", volume_shares=1000,
                       pre_close_fen=None if d == dates[-1] else 1000, open_fen=1110 if d == dates[-1] else 1010,
                       high_fen=1210 if d == dates[-1] else 1100, low_fen=1100 if d == dates[-1] else 1000,
                       close_fen=1210 if d == dates[-1] else 1100) for d in dates] for c in codes}
    return cur, board_insights.analyze(runs, quotes, dates), runs[-2], runs[-3]


def test_failed_batch_and_unrequested_members_have_separate_reasons(monkeypatch):
    stocks = [dict(code=str(600000 + i), price_fen=1210, pool="closed") for i in range(801)]
    theme = dict(id="a", complete=True, members=stocks)
    monkeypatch.setattr(provider, "get_market_now", lambda _: NOW)
    monkeypatch.setattr(provider.requests, "get", lambda *a, **k: SimpleNamespace(status_code=429))
    assert provider.closing_quotes(DAY, stocks, [theme]) == {}
    assert theme["quote_gaps"]["600000"] == "request"
    assert theme["quote_gaps"]["600100"] == "stopped"
    assert theme["quote_gaps"]["600800"] == "budget"


def test_members_with_unusable_quotes_never_contribute_to_equal_weight(monkeypatch):
    codes = [str(600000 + i) for i in range(7)]
    theme = dict(id="a", name="样本", complete=True, expected=7, members=[dict(code=c) for c in codes])
    content = b"".join([_quote(codes[0]), _quote(codes[1], {6: "0", 30: "20261217091000"}),
                        _quote(codes[2], {30: "20261217120000"}), _quote(codes[3], {30: "20261216160000"}),
                        _quote(codes[4]) * 2, _quote(codes[5], {5: "bad"})])
    monkeypatch.setattr(provider, "get_market_now", lambda _: NOW)
    monkeypatch.setattr(provider.requests, "get", lambda *a, **k: SimpleNamespace(status_code=200, content=content))
    monkeypatch.setattr(board_archive, "trading_sessions", lambda *a: DAYS)
    stock = dict(code=codes[0], name="样本" + codes[0], pool="closed", price_fen=1210)
    board_archive._attach_quotes(DAY, [stock], [theme])
    assert "return_window" not in theme and "closing_quote" in stock
    assert list(theme["quote_gaps"].values()) == ["volume", "early", "date", "duplicate", "invalid", "missing"]


@pytest.mark.parametrize(("patch", "reason", "field", "category"), [
    ({2: "600123"}, "symbol", "code", "invalid"),
    ({30: ""}, "timestamp", "quote_at", "invalid"),
    ({30: "20260230160000"}, "timestamp", "quote_at", "invalid"),
    ({3: "bad"}, "number", "close", "invalid"),
    ({3: "12.1001"}, "number", "close", "invalid"),
    ({47: "bad"}, "number", "limit_up", "invalid"),
    ({6: "0.5"}, "number", "volume", "invalid"),
    ({4: "--"}, "price", "reference", "invalid"),
    ({3: "0"}, "price", "close", "invalid"),
    ({34: "15"}, "ohlc", None, "invalid"),
    ({1: ""}, "name", "name", "invalid"),
    ({30: "20261216160000"}, "date", "quote_at", "date"),
    ({30: "20261217170000"}, "future", "quote_at", "date"),
    ({30: "20261217145959"}, "early", "quote_at", "early"),
    ({6: "0"}, "volume", "volume", "volume"),
])
def test_rejection_detail_preserves_the_existing_coarse_category(patch, reason, field, category):
    rejected, details = {}, {}
    assert not provider._parse(_quote("600000", patch), ["sh600000"], DAY, NOW,
                               rejected=rejected, details=details)
    assert rejected == {"600000": category}
    assert details["600000"]["reason"] == reason
    assert details["600000"].get("field") == field


def test_short_duplicate_and_valid_quotes_have_unambiguous_bounded_evidence():
    rejected, details = {}, {}
    short = b'v_sh600000="old~two";'
    assert not provider._parse(short, ["sh600000"], DAY, NOW, rejected=rejected, details=details)
    assert details["600000"] == dict(reason="fields", field="field_count", value="2")
    good = _quote("600000", {47: "--"})
    assert provider._parse(good, ["sh600000"], DAY, NOW, rejected=rejected, details=details)
    assert not rejected and not details  # Missing optional limits stay accepted, exactly as before.
    assert not provider._parse(good + good, ["sh600000"], DAY, NOW, rejected=rejected, details=details)
    assert details["600000"] == {"reason": "duplicate"}
    bad = _quote("600000", {3: "x" * 1000})
    assert not provider._parse(bad, ["sh600000"], DAY, NOW, details=details)
    assert len(details["600000"]["value"]) == 48


def test_quote_request_exception_is_counted_once_without_retry(monkeypatch):
    import requests

    calls = []

    def failed(*args, **kwargs):
        calls.append(args)
        raise requests.ConnectionError("private request context")

    monkeypatch.setattr(provider.requests, "get", failed)
    stocks = [dict(code="600000", pool="closed", price_fen=1210)]
    audit = {}
    assert provider.closing_quotes(DAY, stocks, [], audit=audit) == {}
    assert len(calls) == audit["http_requests"] == 1
    assert audit["stop"] == "ConnectionError" and "private" not in str(audit)


@pytest.mark.parametrize("mode", ["matched", "volume", "date", "source", "late", "absent"])
def test_cross_source_only_uses_confirmed_price_and_volume(monkeypatch, mode):
    args = _scenario(monkeypatch)
    prior, latest = args[1]["stocks"]["600000"]["bars"][-2:]
    latest["source"] = "tencent" if mode != "source" else "sina"
    proof = dict(prior)
    if mode == "volume":
        proof["volume_shares"] += 1
    if mode == "late":
        latest["observed_at"] = "2026-12-18T16:40:00+08:00"
    if mode != "absent":
        latest["comparison_history"] = {"2026-12-11" if mode == "date" else prior["date"]: proof}
    card = board_candidates.screen(*args)["600000"]
    assert card["selected"] == (mode == "matched")
    assert bool(card["window"]) == (mode == "matched")
    assert (card["acceleration"] != "未知") == (mode == "matched")
    assert prior["source"] == "test"


def test_frozen_quote_qualifies_with_peer_comparison_and_relay(monkeypatch):
    args = _scenario(monkeypatch)
    row = board_candidates.screen(*args)["600000"]
    assert row["selected"] and row["role"] == "龙头候选"
    assert "昨日 1 板" in row["relay"] and "3 只成分等权" in row["window"]
    assert row["theme_closed"] == 3
    assert args[1]["quality_overview"]["references"] == 3
    args[0]["themes"][0]["return_window"]["prices"].pop("600002")
    assert not board_candidates.screen(*args)["600000"]["selected"]


def test_pool_conflict_is_explicit_and_cannot_be_a_selected_candidate(monkeypatch):
    args = _scenario(monkeypatch)
    stock = args[0]["stocks"][0]
    stock["closing_quote"]["limit_up_fen"] += 1
    choice = board_candidates.screen(*args)[stock["code"]]
    assert not choice["selected"] and any("池价冲突" in r for r in choice["reasons"])


@pytest.mark.parametrize("patch", [
    {47: ""}, {48: "9.89"}, {61: "OTHER"}, {30: "20261217140000"}, {1: "ST样本"}, {4: "10"},
])
def test_wrong_or_missing_qualification_blocks_the_candidate(monkeypatch, patch):
    assert not board_candidates.screen(*_scenario(monkeypatch, patch))["600000"]["selected"]


def test_discontinuous_and_short_history(monkeypatch):
    args = _scenario(monkeypatch)
    bars = args[1]["stocks"]["600000"]["bars"]
    bars[-2]["close_fen"] = 1099
    row = board_candidates.screen(*args)["600000"]
    assert not row["selected"] and row["window"] is None
    bars[-2]["close_fen"] = 1100
    bars.pop(0)
    assert not board_candidates.screen(*args)["600000"]["selected"]
