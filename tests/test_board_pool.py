"""Offline checks of the real pool validators and normalization at the HTTP boundary."""

from datetime import date, datetime
from unittest.mock import patch

import pytest
import requests

from data_provider.board_news import THS_BROKEN_URL, THS_POOL_URL
from data_provider.board_pool import fetch_pool
from data_provider.market_sentiment import LimitPoolUnavailable


DAY = date(2026, 12, 15)
EM = {
    "c": "000001", "n": "示例", "m": 0, "p": 7460, "hs": 2.6, "amount": 123000000,
    "fund": 5001000, "zbc": 0, "hybk": "电力", "lbc": 3, "fbt": 92502, "lbt": "09:30:01",
}
THS = {
    "code": "000002", "name": "另一只", "latest": 9.17, "turnover_rate": 6.2, "turnover": 271843000,
    "first_limit_up_time": "1797314033", "last_limit_up_time": "1797315077", "reason_type": "设备+电力",
    "order_amount": 1.5372673E8, "high_days": "5天3板", "open_num": None,
}


@pytest.fixture
def apis():
    with patch("data_provider.market_sentiment.requests.Session") as session, patch(
        "data_provider.board_news.requests.get"
    ) as ths:
        eastmoney = session.return_value.__enter__.return_value.get
        eastmoney.return_value.json.return_value = {
            "rc": 0, "data": {"qdate": 20261215, "tc": 1, "pool": [EM.copy()]},
        }
        ths.return_value.json.return_value = {
            "status_code": 0, "data": {
                "page": {"page": 1, "count": 1, "limit": 200, "total": 1},
                "info": [THS.copy()],
            },
        }
        yield eastmoney, ths


def test_archive_full_pool_and_normalize_units(apis):
    eastmoney, ths = apis
    stocks = [dict(EM, c=f"{i:06d}") for i in range(1, 54)]
    eastmoney.return_value.json.return_value["data"].update(tc=len(stocks), pool=stocks)
    result = fetch_pool(DAY, "closed")
    assert result["source"] == "eastmoney" and result["trade_date"] == DAY.isoformat()
    assert len(result["rows"]) == 53
    assert result["rows"][0] == {
        "code": "000001", "name": "示例", "industry": "电力", "first_seal": "09:25:02",
        "last_seal": "09:30:01", "price_fen": 746, "amount_yuan": 123000000, "turnover_pct": 2.6,
        "seal_yuan": 5001000, "reason": None, "streak": 3, "break_count": 0,
    }
    assert "ut=" not in result["url"]
    assert eastmoney.call_count == 1
    ths.assert_not_called()


def test_missing_fields_are_distinct_from_zero_on_a_broken_board(apis):
    eastmoney, _ = apis
    row = eastmoney.return_value.json.return_value["data"]["pool"][0]
    row.update(hs="NaN", zbc=2, p=1234, amount="-", lbt=None)
    stock = fetch_pool(DAY, "broken")["rows"][0]
    assert stock["break_count"] == 2
    assert stock["price_fen"] is stock["amount_yuan"] is stock["turnover_pct"] is None
    assert stock["seal_yuan"] is stock["streak"] is stock["last_seal"] is None


def test_verified_empty_does_not_retry(apis):
    eastmoney, ths = apis
    eastmoney.return_value.json.return_value["data"].update(tc=0, pool=[])
    assert fetch_pool(DAY, "broken")["rows"] == []
    ths.assert_not_called()


@pytest.mark.parametrize("kind", ["closed", "broken"])
def test_wrong_date_never_used_for_detail_and_supplier_not_merged(apis, kind):
    eastmoney, ths = apis
    eastmoney.return_value.json.return_value["data"]["qdate"] = 20261216
    result = fetch_pool(DAY, kind)
    assert result["source"] == "ths" and result["fallback_reason"]
    assert ths.call_count == 1
    assert ths.call_args.args[0] == (THS_POOL_URL if kind == "closed" else THS_BROKEN_URL)
    stock, = result["rows"]
    assert stock["code"] == THS["code"] and stock["reason"] == THS["reason_type"]
    assert stock["price_fen"] == 917 and stock["amount_yuan"] == 271843000
    assert stock["first_seal"] == "13:53:53" and stock["last_seal"] == "14:11:17"
    assert stock["break_count"] is None and stock["streak"] is None
    assert stock["seal_yuan"] == (153726730 if kind == "closed" else None)
    assert "date=20261215" in stock["source_url"]
    assert datetime.fromisoformat(stock["observed_at"]).tzinfo


@pytest.mark.parametrize("high_days, expected", [("首板", 1), ("3天3板", 3), ("4天2板", None), (None, None)])
def test_ths_never_treats_nonconsecutive_boards_as_streak(apis, high_days, expected):
    eastmoney, ths = apis
    eastmoney.side_effect = requests.Timeout
    ths.return_value.json.return_value["data"]["info"][0]["high_days"] = high_days
    assert fetch_pool(DAY, "closed")["rows"][0]["streak"] == expected


@pytest.mark.parametrize("edit", [
    {"tc": 2}, {"tc": 2, "pool": [EM, EM]}, {"pool": [dict(EM, fbt="27:00:00")]},
    {"pool": [dict(EM, fbt=134512, lbt=92500)]}, {"pool": [dict(EM, lbc=0)]},
])
def test_corrupt_primary_and_undated_secondary_are_not_an_empty_market(apis, edit):
    eastmoney, ths = apis
    eastmoney.return_value.json.return_value["data"].update(edit)
    ths.return_value.json.return_value["data"].update(info=[], page={"total": 0})
    with pytest.raises(LimitPoolUnavailable, match="closed pool unavailable"):
        fetch_pool(DAY, "closed")


def test_both_wrong_dates_fail(apis):
    with pytest.raises(LimitPoolUnavailable):
        fetch_pool(date(2026, 12, 14), "broken")


def test_rejects_unknown_pool_before_network(apis):
    with pytest.raises(ValueError, match="closed or broken"):
        fetch_pool(DAY, "unknown")
    for api in apis:
        api.assert_not_called()
