"""Coverage denominators and time boundaries must remain meaningful under partial data."""

from copy import deepcopy

from src.services.board_quality import overview


def _run():
    return {
        "id": 1, "is_backfill": False, "closed": 1, "broken": 1,
        "sources": {"closed": {"status": "ok", "count": 1}, "broken": {"status": "ok"},
                    "themes": {"status": "partial", "errors": ["page_count_mismatch"]}},
        "stocks": [{"code": "000001", "pool": "closed", "streak": 1, "break_count": 0},
                   {"code": "000002", "pool": "broken", "streak": None}],
        "themes": [{"id": "a", "complete": True, "expected": 1, "members": [{"code": "000001"}]},
                   {"id": "b", "complete": True, "expected": 1, "members": [{"code": "000001"}]},
                   {"id": "c", "complete": False, "expected": 2, "members": [{"code": "000002"}]}],
        "items": [{"kind": "attribution", "code": "000001"},
                  {"kind": "announcement", "code": "000001", "published_at": None}],
    }


def _overview(run, series=None):
    return overview(run, series or {}, ["2026-12-14", "2026-12-15"], [None, run])


def test_diagnostics_distinguish_unknown_legacy_and_invalid_quotes():
    run = _run()
    run["sources"]["themes"]["errors"] = ["gn_a: invalid separate member count"]
    run["stocks"][0]["streak"] = 2
    run["themes"][0]["quote_gaps"] = {"000001": "volume"}
    result = _overview(run)
    assert result["member_checks"] == [dict(name="gn_a", status="legacy")]
    assert result["theme_windows"][0]["failures"] == {"volume": 1}
    assert [t["valid"] for t in result["theme_windows"]] == [0, None]
    assert result["streak_sources"][0]["status"] == "missing"
    assert result["mixed_count"] == result["window_ready"] == 0


def test_complete_members_only_and_deduplicated_stocks_with_missing_session():
    run = _run()
    original = deepcopy(run)
    q = _overview(run)
    assert (q["theme_matched"], q["theme_total"]) == (1, 2)
    assert (q["attributed"], q["closed_total"]) == (1, 1)
    assert q["history"][0] == {"trade_date": "2026-12-14", "run_id": None}
    assert q["history"][1]["theme_matched"] == 1
    assert q["sources"][2]["issues"] == ["page_count_mismatch"]
    assert q["sources"][2]["observed_at"] is None  # No invented acquisition time.
    assert run == original


def test_zero_break_count_is_known_and_broken_stock_does_not_need_a_streak():
    q = _overview(_run())
    fields = {f["key"]: f for f in q["fields"]}
    assert fields["streak"] == {"key": "streak", "label": "连板数（涨停股）", "missing": 0, "total": 1}
    assert fields["break_count"]["missing"] == 1
    assert q["published_unknown"] == 1 and q["attribution_time_unknown"] == 1


def test_missing_pool_or_historical_membership_never_becomes_verified_zero():
    run = _run()
    run.update(closed=None, is_backfill=True)
    run["sources"]["closed"] = {"status": "conflict"}
    q = _overview(run)
    assert q["closed_total"] is None and q["theme_total"] is None and not q["pools_verified"]
    run.update(closed=0, broken=0, stocks=[], themes=[], items=[], is_backfill=False)
    run["sources"]["closed"]["status"] = "ok"
    q = _overview(run)
    assert q["closed_total"] == 0 and q["stocks"] == 0 and q["pools_verified"]
    assert q["theme_total"] is None


def test_price_conflict_and_missing_reference_do_not_count_as_verified():
    q = _overview(_run(), {
        "000001": {"price_status": "ok", "bars": [{"date": "2026-12-15", "pre_close_fen": None}]},
        "000002": {"price_status": "mismatch", "bars": []},
    })
    assert (q["price_ok"], q["price_missing"], q["price_mismatch"], q["references"]) == (1, 0, 1, 0)
    assert q["window_missing"] == 3 and q["window_days"] == 2
    assert q["price_issues"] == [{"code": "000002", "name": None, "reason": "收盘价与股票池冲突"}]


def test_unsupported_symbol_is_retained_and_explained():
    run = _run()
    run["stocks"][1]["code"] = "900001"
    q = _overview(run, {"900001": {"price_status": "missing", "bars": []}})
    assert q["stocks"] == 2 and q["price_missing"] == 1
    issue = next(i for i in q["price_issues"] if i["code"] == "900001")
    assert "尚不支持" in issue["reason"]


def test_legacy_gap_does_not_invent_provider_response_or_change_denominator():
    run = _run()
    run["stocks"][0]["code"] = "920876"
    run["items"] = []
    q = _overview(run)
    assert (q["attributed"], q["closed_total"]) == (0, 1)
    assert "尚不支持" not in q["price_issues"][0]["reason"]
    issue, = q["attribution_issues"]
    assert "未收录" not in issue["reason"] and "北交所" in issue["reason"]
    run["sources"]["news"] = {"attribution_gaps": {"920876": "not_listed"}}
    assert "未收录" in _overview(run)["attribution_issues"][0]["reason"]
