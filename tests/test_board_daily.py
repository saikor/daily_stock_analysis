"""Daily archive tests at the public HTTP boundary, without live market dependencies."""

from datetime import date, datetime
from unittest.mock import Mock, patch

import pytest
import requests

from data_provider.board_daily import RateLimited, fetch_daily


DAY = date(2026, 12, 15)
CODE = "600719"
PREVIOUS = "2026-12-14,6.78,6.78,6.78,6.78,50994,34573748.22,0,10.06,0.62,1.26"
CLOSED = "2026-12-15,7.46,7.46,7.46,7.46,111933,83501899.57,0,10.03,0.68,2.77"
RAW = ["2026-12-15", "7.460", "7.460", "7.460", "7.460", "111933.000"]


def _response(payload=None, status=200):
    response = Mock(status_code=status, headers={"Retry-After": "120"})
    response.json.return_value = payload
    return response


def _eastmoney(**overrides):
    data = {"market": 1, "code": CODE, "klines": [PREVIOUS, CLOSED]}
    return _response({"rc": 0, "data": {**data, **overrides}})


def _tencent(symbol="sh600719", **overrides):
    return _response({"code": 0, "data": {symbol: {"day": [RAW], **overrides}}})


def _quote(stamp="20261215161445", code=CODE, price="7.46"):
    fields = [""] * 49
    fields[2:5] = [code, price, "6.78"]
    fields[30] = stamp
    fields[35] = "7.46/111933/83501899"
    return {"sh600719": fields}


@pytest.fixture
def request_get():
    with patch("data_provider.board_daily.requests.get") as get, patch(
        "data_provider.board_daily.get_market_now", return_value=datetime(2026, 12, 15, 16)
    ):
        yield get


def test_eastmoney_unadjusted_order_amount_units_and_reference(request_get):
    # An ex-rights reference can differ from the preceding bar's close.
    down = "2026-12-15,5.20,5.10,5.21,5.08,900,461876.50,2.48,-2.67,-0.14,1.26"
    request_get.return_value = _eastmoney(klines=[PREVIOUS, down])
    result = fetch_daily(CODE, DAY)
    assert result["code"] == CODE
    assert result["source"] == "eastmoney" and "fqt=0" in result["url"]
    params = request_get.call_args.kwargs["params"]
    assert params["end"] == "20261215" and params["fqt"] == 0
    assert params["secid"] == "1.600719" and params["lmt"] == 30 and params["klt"] == 101
    assert request_get.call_args.kwargs["timeout"] == (4, 8)
    assert request_get.call_count == 1
    assert result["rows"][-1] == {
        "date": "2026-12-15", "open_fen": 520, "close_fen": 510, "low_fen": 508, "high_fen": 521,
        "volume_shares": 90000, "amount_yuan": 461877, "pre_close_fen": 524,
    }


def test_beijing_symbol_market_volume_and_reference(request_get):
    request_get.return_value = _eastmoney(market=0, code="920876", klines=[CLOSED])
    bar, = fetch_daily("920876", DAY, count=1, require_symbol=True)["rows"]
    assert request_get.call_args.kwargs["params"]["secid"] == "0.920876"
    assert bar["volume_shares"] == 11193300 and bar["pre_close_fen"] == 678


def test_beijing_fallback_keeps_shares_and_never_uses_unverified_quote_for_followup(request_get):
    request_get.side_effect = [_eastmoney(code="920876", market=1), _response([_sina(str(DAY))])]
    result = fetch_daily("920876", DAY)
    assert result["source"] == "sina"
    assert request_get.call_args.kwargs["params"]["symbol"] == "bj920876"
    assert result["rows"][0]["volume_shares"] == int(_sina(str(DAY))["volume"])
    request_get.side_effect = [_eastmoney(code="920875", market=0)]
    with pytest.raises(ValueError):
        fetch_daily("920876", DAY, count=1, require_symbol=True)
    assert request_get.call_count == 3


def test_optional_missing_values_do_not_use_prior_day_or_zero(request_get):
    request_get.return_value = _eastmoney(
        market=0, code="000715", klines=[PREVIOUS, "2026-12-15,7.46,7.46,7.46,7.46,-,--,0,10.03,,2.77"],
    )
    stock = fetch_daily("000715", DAY)["rows"][-1]
    assert request_get.call_args.kwargs["params"]["secid"] == "0.000715"
    assert stock["pre_close_fen"] is stock["volume_shares"] is stock["amount_yuan"] is None


@pytest.mark.parametrize("bad", [
    {"klines": [PREVIOUS]}, {"klines": [CLOSED, CLOSED]}, {"klines": [CLOSED, PREVIOUS]},
    {"klines": [CLOSED.replace("12-15", "12-16"), CLOSED]},
    {"klines": [CLOSED.replace("7.46", "7.461")]},
    {"klines": [CLOSED.replace("7.46", "0.00")]},
    {"klines": [CLOSED.replace("111933", "-1")]},
    {"klines": [CLOSED.replace("83501899.57", "NaN")]},
    {"klines": [CLOSED.replace("7.46,7.46", "8.43,7.46", 1)]},
    {"code": "600000"}, {"market": 0}, {"fqt": 1}, {"klines": ["incomplete"]},
])
def test_invalid_primary_never_mixed_with_fallback(request_get, bad):
    request_get.side_effect = [_eastmoney(**bad), _tencent()]
    result = fetch_daily(CODE, DAY)
    assert result["source"] == "tencent" and len(result["rows"]) == 1
    assert result["code"] == CODE
    assert result["rows"][0]["amount_yuan"] is None
    assert request_get.call_args.kwargs["params"]["param"] == "sh600719,day,,2026-12-15,30,"


def test_count_overflow_and_unexpected_adjustment_fail_closed(request_get):
    request_get.side_effect = [_eastmoney(), _tencent(qfqday=[RAW]), _response(status=503)]
    with pytest.raises(ValueError, match="No verified"):
        fetch_daily(CODE, DAY, count=1)


@pytest.mark.parametrize("bad", [
    {"day": []}, {"day": [RAW, RAW]}, {"day": [["2026-12-16", *RAW[1:]]]},
    {"day": None, "qfqday": [RAW]}, {"hfqday": [RAW]}, {"symbol": "sh600000"}, {"day": [[]]},
])
def test_tencent_dates_membership_and_adjustment_validation(request_get, bad):
    request_get.side_effect = [requests.Timeout, _tencent(**bad), _response(status=503)]
    with pytest.raises(ValueError, match="No verified"):
        fetch_daily(CODE, DAY)


def test_tencent_volume_and_same_day_quote(request_get):
    request_get.side_effect = [_response(status=500), _tencent(qt=_quote())]
    stock = fetch_daily(CODE, DAY)["rows"][0]
    assert stock["volume_shares"] == 11193300
    assert stock["amount_yuan"] == 83501899 and stock["pre_close_fen"] == 678


@pytest.mark.parametrize("code", ["688981", "689009"])
def test_tencent_star_does_not_multiply_by_one_hundred(request_get, code):
    request_get.side_effect = [_response(status=503), _tencent("sh" + code)]
    assert fetch_daily(code, DAY)["rows"][0]["volume_shares"] == 111933


@pytest.mark.parametrize("quote", [
    _quote("20261216161502"), _quote("20261214161012"), _quote("20261215143000"),
    _quote(price="7.47"), _quote(code="600718"), _quote(stamp="unknown"),
])
def test_unverified_embedded_quote_cannot_leak_into_history(request_get, quote):
    request_get.side_effect = [requests.Timeout, _tencent(qt=quote)]
    stock = fetch_daily(CODE, DAY)["rows"][0]
    assert stock["amount_yuan"] is stock["pre_close_fen"] is None


@pytest.mark.parametrize("delay_primary", [True, False])
def test_429_aborts_without_retry_or_further_requests(request_get, delay_primary):
    responses = ([_response(status=500)] if delay_primary else []) + [_response(status=429)]
    request_get.side_effect = responses
    with pytest.raises(RateLimited) as caught:
        fetch_daily(CODE, DAY)
    assert caught.value.retry_after == "120"
    assert request_get.call_count == len(responses)


@pytest.mark.parametrize("code,day,count", [
    ("sh600719", DAY, 30), ("60071", DAY, 2), ("510300", DAY, 2), (CODE, DAY, 0),
    (CODE, DAY, 251), (CODE, DAY, True), (CODE, date(2026, 12, 16), 2), (CODE, date(2026, 12, 12), 2),
])
def test_reject_bad_inputs_before_network(request_get, code, day, count):
    with pytest.raises(ValueError):
        fetch_daily(code, day, count)
    request_get.assert_not_called()


def test_today_before_after_hours_close_is_not_ready(request_get):
    with patch("data_provider.board_daily.get_market_now", return_value=datetime(2026, 12, 15, 15, 29)):
        with pytest.raises(ValueError):
            fetch_daily(CODE, DAY)
    request_get.assert_not_called()


def _sina(day="2026-12-14", **changes):
    return {"day": day, "open": "6.78", "close": "6.78", "low": "6.78", "high": "6.78",
            "volume": "5099400", **changes}


def test_sina_recent_window_clipped_at_requested_date(request_get):
    request_get.return_value = _response([_sina("2026-12-11"), _sina(), _sina("2026-12-15")])
    result = fetch_daily(CODE, date(2026, 12, 14), 1, sina_only=True)
    assert "code" not in result  # Sina does not independently echo the security identity.
    assert len(result["rows"]) == 1 and result["source"] == "sina"
    bar = result["rows"][0]
    assert bar["date"] == "2026-12-14" and bar["volume_shares"] == 5099400 and bar["close_fen"] == 678
    assert bar["pre_close_fen"] is bar["amount_yuan"] is None
    assert request_get.call_count == 1 and request_get.call_args.kwargs["params"]["symbol"] == "sh600719"


@pytest.mark.parametrize("invalid", [
    [], {}, [_sina("2026-12-11")], [_sina(), _sina()], [_sina(high="6.70")],
    [_sina(symbol="sh600720")], [None], [_sina(volume="-100")],
])
def test_sina_missing_or_inconsistent_unusable(request_get, invalid):
    request_get.return_value = _response(invalid)
    with pytest.raises(ValueError):
        fetch_daily(CODE, date(2026, 12, 14), sina_only=True)


def test_explicit_sina_rate_limit_does_not_trigger_another_source(request_get):
    request_get.return_value = _response(status=429)
    with pytest.raises(RateLimited):
        fetch_daily(CODE, DAY, sina_only=True)
    request_get.assert_called_once()


def test_auto_falls_back_to_sina_when_two_unavailable(request_get):
    request_get.side_effect = [requests.Timeout, _response(status=501), _response([_sina("2026-12-15")])]
    assert fetch_daily(CODE, DAY)["source"] == "sina"
    assert request_get.call_count == 3


def test_symbol_required_excludes_sina_even_if_both_providers_return_different_codes(request_get):
    request_get.side_effect = [_eastmoney(code="600000"), _tencent("sh600000"), _response([_sina("2026-12-15")])]
    with pytest.raises(ValueError, match="No verified"):
        fetch_daily(CODE, DAY, count=1, require_symbol=True)
    assert request_get.call_count == 2


@pytest.mark.parametrize("source", ["eastmoney", "tencent"])
def test_symbol_required_accepts_verified_single_session_quotes(request_get, source):
    request_get.side_effect = ([_eastmoney(klines=[CLOSED])] if source == "eastmoney"
                               else [requests.Timeout, _tencent(qt=_quote())])
    result = fetch_daily(CODE, DAY, count=1, require_symbol=True)
    assert result["code"] == CODE
    assert result["source"] == source and result["rows"][0]["pre_close_fen"] == 678


def test_symbol_required_and_sina_only_are_mutually_exclusive_before_network(request_get):
    with pytest.raises(ValueError, match="mutually exclusive"):
        fetch_daily(CODE, DAY, sina_only=True, require_symbol=True)
    request_get.assert_not_called()
