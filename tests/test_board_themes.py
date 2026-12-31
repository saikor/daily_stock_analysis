"""Offline checks for current-only concept observations and data quality."""

from datetime import date, datetime, timedelta
import json

import pytest
import requests

from data_provider import board_themes as source


DAY = date(2026, 12, 15)
NOW = datetime.fromisoformat("2026-12-15T16:30:00+08:00")
HTTP_DATE = "Tue, 15 Dec 2026 08:29:00 GMT"


def _response(body, stamp=HTTP_DATE):
    result = requests.Response()
    result.status_code = 200
    result.headers["Date"] = stamp
    if isinstance(body, list):
        body = json.dumps(body)
    result._content = body.encode("gb18030")
    return result


def _ranking(count=2):
    boards = {
        "gn_001": f"gn_001,供暖,{count},10.4,0.4,4.0,500,900,sz000001,6.0,10.60,0.60,样本甲",
        "gn_002": "gn_002,消费电子,1,3,0,0.0,30,50,sz000003,1.2,3.50,0.04,样本丙",
        "gn_003": "gn_003,融资融券,50,20,1,7.0,100,200,sh600003,2.0,10.20,0.20,样本丁",
    }
    return _response("var S_Finance_bankuai_class = " + json.dumps(boards, ensure_ascii=False) + ";")


def _quote(code="000001", *, price="10.60", delta="0.60", instant="20261215160000"):
    fields = [""] * 32
    fields[2:4] = code, price
    fields[30:32] = instant, delta
    return f'v_sz{code}="{"~".join(fields)}";'


def _member(code="000001", price="10.600", delta=0.6):
    return {"symbol": "sz" + code, "code": code, "name": f"样本{code}", "trade": price, "pricechange": delta}


@pytest.fixture
def responses(monkeypatch):
    calls, results = [], []

    def read(self, url, **kwargs):
        calls.append((url, kwargs["params"]))
        assert kwargs["timeout"] == (4, 8)
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(requests.Session, "get", read)
    monkeypatch.setattr(source, "get_market_now", lambda _: NOW)
    monkeypatch.setattr(source.time, "sleep", lambda _: None)
    return calls, results


def test_paged_current_concepts_have_observation_not_historical_effective_time(responses, monkeypatch):
    monkeypatch.setattr(source, "_PAGE_SIZE", 1)
    calls, results = responses
    results.extend([_ranking(), _response(_quote()), _response([_member()]), _response([_member("000002")])])
    metrics = {}
    result = source.fetch_themes(DAY, limit=1, metrics=metrics)
    assert result["errors"] == [] and result["total"] == 3
    assert result["source"] == "sina_concept" and result["trade_date"] == "2026-12-15"
    assert len(result["themes"]) == 1
    theme = result["themes"][0]
    assert theme["name"] == "供暖" and theme["change_pct"] == 4
    assert theme["complete"] and theme["expected"] == 2
    assert [item["code"] for item in theme["members"]] == ["000001", "000002"]
    assert theme["time_basis"] == "observed_only"
    assert theme["collected_at"] == NOW.isoformat()
    assert theme["leader_quote_at"] == "2026-12-15T16:00:00+08:00"
    assert calls[1][0].endswith("sz000001")
    assert [(p["node"], p["page"]) for _, p in calls[2:]] == [("gn_001", 1), ("gn_001", 2)]
    assert metrics == {"http_requests": len(calls)} == {"http_requests": 4}


def test_failed_theme_request_is_measured_without_exposing_request_context(responses):
    calls, results = responses
    results.append(requests.ConnectionError("private request context"))
    metrics = {}
    with pytest.raises(source.ThemeUnavailable):
        source.fetch_themes(DAY, metrics=metrics)
    assert metrics == {"http_requests": 1} and len(calls) == 1


def test_theme_request_count_includes_independent_count_and_all_member_pages(responses):
    calls, results = responses
    members = [_member(f"{i:06}") for i in range(1, 101)]
    results.extend([_ranking(100), _response(_quote()), _response('"100"'),
                    _response(members[:80]), _response(members[80:])])
    metrics = {}
    result = source.fetch_themes(DAY, limit=1, metrics=metrics)
    assert result["themes"][0]["complete"] and metrics["http_requests"] == len(calls) == 5


@pytest.mark.parametrize("when", [NOW - timedelta(days=1), NOW + timedelta(days=1), NOW.replace(hour=14)])
def test_never_fill_a_past_or_future_session_or_before_close(responses, monkeypatch, when):
    monkeypatch.setattr(source, "get_market_now", lambda _: when)
    with pytest.raises(source.ThemeUnavailable, match="today"):
        source.fetch_themes(DAY)
    assert not responses[0]


@pytest.mark.parametrize("data", [
    _quote(instant="20261214160000"), _quote(instant="20261215145959"), _quote(price="10.61"),
    _quote(delta="0.61"), _quote(instant="20261215170200"), _quote(instant="20261215279900"), "",
])
def test_leader_date_or_close_must_match_before_collecting_members(responses, data):
    calls, results = responses
    results.extend([_ranking(), _response(data)])
    result = source.fetch_themes(DAY, 1)
    assert result["themes"] == [] and "unverified" in result["errors"][0]
    assert len(calls) == 2


@pytest.mark.parametrize("second_page", [
    _response([_member()]), _response([]), requests.Timeout("test-timeout"),
    _response([_member("000002")], "Mon, 14 Dec 2026 08:29:00 GMT"),
    _response([_member("000002")], ""), _response("invalid member JSON"),
    _response([{**_member("000002"), "symbol": "sz000004"}]),
])
def test_invalid_second_page_cannot_be_reported_as_full_coverage(responses, monkeypatch, second_page):
    monkeypatch.setattr(source, "_PAGE_SIZE", 1)
    responses[1].extend([_ranking(), _response(_quote()), _response([_member()]), second_page])
    result = source.fetch_themes(DAY, 1)
    assert not result["themes"][0]["complete"] and result["errors"]
    assert len(result["themes"][0]["members"]) == 1


def test_conflicting_count_audited_but_excluded(responses):
    calls, results = responses
    members = [_member(f"{i:06d}") for i in range(1, 101)]
    results.extend([_ranking(100), _response(_quote()), _response('"99"'),
                    _response(members[:80]), _response(members[80:])])
    result = source.fetch_themes(DAY, limit=1)
    assert result["themes"] == [] and result["errors"] and len(calls) == 5
    check, = result["checks"]
    assert check["status"] == "conflict" and check["verified"] == 100
    assert check["ranked"] == 100 and check["node"] == 99 and check["pages"] == [80, 20]


def test_holder_baskets_do_not_use_theme_slots_or_member_request_budget(responses):
    # Both baskets outrank the real themes. Filtering must precede [:limit] and leader requests.
    entries = json.loads(_ranking(1).content.decode("gb18030").partition("=")[2].strip().rstrip(";"))
    entries.update({
        "gn_bxzc": "gn_bxzc,保险重仓,100,10,1,10,500,900,sz000010,6,10,1,持仓甲",
        "gn_sbzc": "gn_sbzc,社保重仓,100,10,1,9,500,900,sz000011,6,10,1,持仓乙",
    })
    calls, results = responses
    results.extend([
        _response("var S_Finance_bankuai_class = " + json.dumps(entries, ensure_ascii=False) + ";"),
        _response(_quote() + "\n" + _quote("000003", price="3.50", delta="0.04")),
        _response([_member()]), _response([_member("000003", "3.500", 0.04)]),
    ])
    result = source.fetch_themes(DAY, limit=2)
    assert result["total"] == 5 and result["errors"] == []
    assert [theme["id"] for theme in result["themes"]] == ["gn_001", "gn_002"]
    assert all(theme["complete"] for theme in result["themes"])
    assert [check["id"] for check in result["checks"]] == ["gn_001", "gn_002"]
    assert len(calls) == 4 and calls[1][0].endswith("sz000001,sz000003")
    assert not any(url == source._COUNT_URL for url, _ in calls)
    assert [params["node"] for _, params in calls[2:]] == ["gn_001", "gn_002"]


@pytest.mark.parametrize("name", ["保险重仓", "社保重仓"])
def test_holder_baskets_are_filtered_before_their_invalid_market_metrics(name):
    errors = []
    entries = {"gn_holder": f"gn_holder,{name},100,0,0,0,0,0,0,0,0,0,--"}
    total, ranked = source._rankings(
        ("var S_Finance_bankuai_class = " + json.dumps(entries, ensure_ascii=False)).encode("gb18030"), errors)
    assert total == 1 and ranked == [] and errors == []


def test_specific_insurance_and_pension_themes_remain_eligible():
    errors = []
    entries = {f"gn_{i}": f"gn_{i},{name},2,10,1,10,500,900,sz000001,6,10,1,样本"
               for i, name in enumerate(("保险", "养老服务"))}
    total, ranked = source._rankings(
        ("var S_Finance_bankuai_class = " + json.dumps(entries, ensure_ascii=False)).encode("gb18030"), errors)
    assert total == 2 and [row["name"] for row in ranked] == ["保险", "养老服务"] and errors == []


@pytest.mark.parametrize("count", ["0", "null", "abc", "123456"])
def test_invalid_count_never_probes_members(responses, count):
    calls, results = responses
    results.extend([_ranking(100), _response(_quote()), _response(count)])
    result = source.fetch_themes(DAY, limit=1)
    assert not result["themes"] and result["checks"][0]["status"] == "invalid_count" and len(calls) == 3


def test_rank_count_capped_at_100_uses_the_node_total(responses):
    members = [_member(f"{i:06d}") for i in range(1, 168)]
    calls, results = responses
    results.extend([_ranking(100), _response(_quote()), _response('"167"'),
                    _response(members[:80]), _response(members[80:160]), _response(members[160:])])
    result = source.fetch_themes(DAY, limit=1)
    theme = result["themes"][0]
    assert theme["expected"] == len(theme["members"]) == 167
    assert theme["complete"] and not result["errors"]
    assert calls[2][0] == source._COUNT_URL


def test_missing_leader_drops_only_one_board_and_reuses_dated_quote_batch(responses):
    calls, results = responses
    results.extend([
        _ranking(1), _response(_quote() + "\n" + _quote("000003", price="3.50", delta="0.04")),
        _response([_member("000002")]), _response([_member("000003", "3.500", 0.04)]),
    ])
    result = source.fetch_themes(DAY, 2)
    assert result["errors"] == ["gn_001: leader missing from member list"]
    assert [t["id"] for t in result["themes"]] == ["gn_002"]
    assert len(calls) == 4 and calls[1][0].endswith("sz000001,sz000003")


def test_member_close_disagrees_with_leaderboard(responses):
    responses[1].extend([_ranking(1), _response(_quote()), _response([_member(price="11.000")])])
    result = source.fetch_themes(DAY, 1)
    assert result["errors"] and not result["themes"]


def test_refuse_silent_change_of_rank_source_or_bad_clock(responses):
    responses[1].extend([_response("<html>oops</html>"), _response("[]", "Mon, 14 Dec 2026 08:01:00 GMT")])
    for _ in range(2):
        with pytest.raises(source.ThemeUnavailable):
            source.fetch_themes(DAY)
