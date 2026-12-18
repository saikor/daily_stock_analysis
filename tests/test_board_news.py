"""Offline checks with the public THS and Eastmoney response shapes."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
import requests

from data_provider import board_news as news


DAY = date(2026, 12, 15)
SH = timezone(timedelta(hours=8))
SEAL = str(int(datetime(2026, 12, 15, 9, 41, tzinfo=SH).timestamp()))
ROW = {
    "code": "000001", "name": "示例", "first_limit_up_time": SEAL,
    "last_limit_up_time": SEAL, "reason_type": "机器人+零部件＋机器人",
}
NOTICE = {
    "art_code": "AN202612150001", "display_time": "2026-12-15 18:10:21:349",
    "notice_date": "2026-12-16 00:00:00", "title_ch": "示例公告", "codes": [{"stock_code": "000001"}],
}


def _pool(rows, *, page=1, total=None):
    total = len(rows) if total is None else total
    return {
        "status_code": 0,
        "data": {
            "page": {"page": page, "total": total, "limit": 200, "count": (total + 199) // 200},
            "info": deepcopy(rows),
        },
    }


def _notices(rows):
    return {
        "success": 1,
        "data": {"page_index": 1, "page_size": 100, "total_hits": len(rows), "list": deepcopy(rows)},
    }


@pytest.fixture
def serve(monkeypatch):
    # Fixed receipt time even on hosts without a local Shanghai zone database.
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 12, 15, 22, 30, tzinfo=SH).astimezone(tz)

    monkeypatch.setattr(news, "datetime", Clock)
    get = Mock()
    monkeypatch.setattr(news.requests, "get", get)

    def respond(*responses):
        get.side_effect = [
            response if isinstance(response, BaseException) else Mock(json=Mock(return_value=response))
            for response in responses
        ]
        return get

    return respond


def test_notice_display_and_publication_are_separate_from_receipt_and_seal(serve):
    other = {**ROW, "code": "000002"}
    request = serve(_pool([ROW, other]), _notices([
        NOTICE, NOTICE, {**NOTICE, "display_time": "2026-12-14 20:30:00"},
        {**NOTICE, "codes": [{"stock_code": "000002"}]},
    ]))
    result = news.fetch_news(DAY, ["000001", "000001"])
    assert result["errors"] == []
    attribution, announcement = result["items"]
    assert attribution["kind"] == "attribution"
    assert attribution["published_at"] is None
    assert attribution["themes"] == ["机器人", "零部件"]
    assert attribution["summary"] == ROW["reason_type"]
    assert "date=20261215" in attribution["url"]
    assert announcement["kind"] == "announcement"
    assert announcement["url"].endswith("/000001/AN202612150001.html")
    assert announcement["published_at"] == "2026-12-15T18:10:21.349+08:00"
    assert announcement["observed_at"] == attribution["observed_at"] == "2026-12-15T22:30:00.000+08:00"
    assert request.call_args.kwargs["params"]["stock_list"] == "000001"
    assert request.call_args.kwargs["params"]["end_time"] == "2026-12-16"
    assert all(call.kwargs["timeout"] == (4, 8) for call in request.call_args_list)


@pytest.mark.parametrize("rows", [
    [], [ROW, ROW], [{**ROW, "code": "ABCDEF"}],
    [{**ROW, "first_limit_up_time": str(int(SEAL) - 86400)}],
    [{**ROW, "last_limit_up_time": str(int(SEAL) + 86400)}],
    [{**ROW, "last_limit_up_time": str(int(SEAL) - 1)}],
    [{**ROW, "last_limit_up_time": None}],
])
def test_empty_or_unverified_pool_does_not_remove_announcements(serve, rows):
    serve(_pool(rows), _notices([NOTICE]))
    result = news.fetch_news(DAY, ["000001"])
    assert [item["kind"] for item in result["items"]] == ["announcement"]
    assert result["errors"][0].startswith("THS:")


def test_ths_page_count_and_cross_page_duplicates(serve):
    first = _pool([{**ROW, "code": f"{n:06}"} for n in range(1, 201)], total=201)
    second = _pool([{**ROW, "code": "000201"}], page=2, total=201)
    serve(first, second)
    rows = news.fetch_ths_rows(DAY)
    assert len(rows) == 201
    assert "page=2" in rows[-1]["source_url"]
    for invalid in [_pool([ROW], page=2, total=201), _pool([], page=2, total=201)]:
        serve(first, invalid)
        with pytest.raises(ValueError):
            news.fetch_ths_rows(DAY)


def test_missing_reasons_distinguish_absent_row_empty_field_and_request_failure(serve):
    serve(_pool([ROW, {**ROW, "code": "000002", "reason_type": "暂无＋--"}]), _notices([]))
    result = news.fetch_news(DAY, ["000001", "000002", "920876"])
    assert result["attribution_gaps"] == {"000002": "label_missing", "920876": "not_listed"}
    assert [i["code"] for i in result["items"]] == ["000001"]
    serve(requests.Timeout("secret"), _notices([]))
    result = news.fetch_news(DAY, ["920876"])
    assert result["attribution_gaps"] == {"920876": "source_failed"}
    assert "secret" not in str(result)


def test_broken_uses_other_endpoint_and_keeps_raw_fields(serve):
    broken = {**ROW, "reason_type": None, "latest": 12.34, "high_days": None}
    request = serve(_pool([broken]))
    actual, = news.fetch_ths_rows(DAY, broken=True)
    assert request.call_args.args[0] == news.THS_BROKEN_URL
    assert all(actual[key] == value for key, value in broken.items())


def test_unknown_publication_or_future_notices_are_not_assumed_visible(serve):
    bad = [{**NOTICE, "display_time": stamp} for stamp in (None, "2026-12-15", "2026-12-15 22:31:00:000")]
    serve(_notices(bad + [NOTICE]))
    result = news.fetch_news(DAY, ["000001"], include_attributions=False)
    assert len(result["items"]) == 1
    assert result["errors"] == ["Eastmoney: 3 invalid announcements omitted"]


def test_no_input_codes_use_all_dated_reasons_and_retain_on_notice_timeout(serve):
    serve(_pool([ROW, {**ROW, "code": "000002", "reason_type": None}]), requests.Timeout("private details"))
    result = news.fetch_news(DAY, [])
    assert [item["code"] for item in result["items"]] == ["000001"]
    assert result["errors"] == ["Eastmoney: request failed (Timeout)"]


def test_no_duplicate_request_on_pool_fallback_and_notices_are_batched(serve):
    request = serve(_notices([]), _notices([]))
    result = news.fetch_news(DAY, [f"{n:06}" for n in range(1, 83)], include_attributions=False)
    assert not result["errors"] and not result["items"]
    assert request.call_count == 2
    assert request.call_args.kwargs["params"]["stock_list"] == "000081,000082"


def test_bad_symbols_rejected_before_requests(serve):
    request = serve()
    with pytest.raises(ValueError, match="stock code"):
        news.fetch_news(DAY, ["000001,000002"])
    request.assert_not_called()


def test_http_error_redaction_and_missing_attribution(serve):
    response = requests.Response()
    response.status_code = 429
    serve(_pool([{**ROW, "reason_type": "未知"}]), requests.HTTPError("private details", response=response))
    result = news.fetch_news(DAY, ["000001"])
    assert result["items"] == []
    assert result["errors"] == ["Eastmoney: HTTP 429"]


def test_later_page_missing_keeps_verified_announcement_rows(serve):
    page = _notices([{**NOTICE, "art_code": f"AN{n}"} for n in range(100)])
    page["data"]["total_hits"] = 101
    serve(page, _notices([]))
    result = news.fetch_news(DAY, ["000001"], include_attributions=False)
    assert len(result["items"]) == 100
    assert result["errors"] == ["Eastmoney: inconsistent announcement page or count"]
