"""Coverage denominators and time boundaries must remain meaningful under partial data."""

from copy import deepcopy

from src.services.board_quality import coverage_trend, overview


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


def test_old_archives_do_not_gain_invented_measurements_or_rejection_details():
    run = _run()
    run["themes"][0]["quote_gaps"] = {"000001": "invalid"}
    q = _overview(run)
    assert "collection_metrics" not in q
    assert q["theme_windows"][0]["failures"] == {"invalid": 1}
    assert "rejection_reasons" not in q["theme_windows"][0]


def test_new_measurements_and_precise_rejections_do_not_replace_coarse_contracts():
    run = _run()
    run["sources"]["themes"].update(collection_metrics=dict(http_requests=3, duration_ms=1500),
                                    quote_metrics=dict(http_requests=0, duration_ms=0, skipped="calendar"),
                                    quote_rejections={"000001": dict(reason="fields", field="field_count", value="32")})
    run["themes"][0]["quote_gaps"] = {"000001": "invalid"}
    original = deepcopy(run)
    q = _overview(run)
    assert q["collection_metrics"]["quote_metrics"]["http_requests"] == 0
    assert q["theme_windows"][0]["failures"] == {"invalid": 1}
    assert q["theme_windows"][0]["rejection_reasons"] == {"fields": 1}
    assert run == original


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


def _trend(run, quotes=None):
    return coverage_trend([run], quotes or {}, ["2026-12-14", "2026-12-15"], calendar_ok=True)["days"][0]


def test_trend_preserves_gaps_and_does_not_treat_backfill_as_natural():
    backfill = dict(_run(), id=2, is_backfill=True)
    dates = ["2026-12-11", "2026-12-14", "2026-12-15"]
    trend = coverage_trend([backfill, None, _run()], {}, dates, calendar_ok=True)
    assert trend["counts"] == {"backfill": 1, "missing": 1, "natural": 1}
    first, gap, selected = trend["days"]
    assert first == {"trade_date": dates[0], "kind": "backfill", "run_id": 2}
    assert gap == {"trade_date": dates[1], "kind": "missing", "run_id": None}
    assert selected["matched"] == 1 and selected["stocks"] == 2


def test_trend_separates_no_sample_missing_source_and_measured_zero():
    run = _run()
    empty = _trend(dict(run, stocks=[], closed=0, broken=0))
    assert empty["matched"] is empty["ready"] is empty["same"] is None
    assert empty["windows"] == empty["streaks"] == empty["stocks"] == 0
    unlisted = _trend(dict(run, themes=[]))
    assert unlisted["matched"] is unlisted["complete"] is unlisted["issues"] is None
    run["themes"] = [dict(run["themes"][0], members=[{"code": "000003"}])]
    zero = _trend(run)
    assert zero["matched"] == 0 and zero["stocks"] == 2 and zero["ready"] is None
    run["stocks"][0]["streak"] = None
    assert _trend(run)["unknown_streaks"] == 1


def test_trend_deduplicates_failed_themes_and_quote_codes_but_counts_each_window():
    run = _run()
    run["sources"]["themes"]["checks"] = [
        dict(id="c", name="重叠异常", status="incomplete"),
        dict(id="d", name="被拒绝的名单", status="conflict"),
    ]
    for theme in run["themes"][:2]:
        theme["quote_gaps"] = {"000001": "volume"}
    run["themes"].append(dict(id="e", complete=True, expected=1, members=[{"code": "000001"}]))
    original = deepcopy(run)
    trend = _trend(run)
    assert run == original
    assert trend["complete"] == 3 and len(trend["issues"]) == 2
    assert trend["matched"] == 1 and trend["windows"] == 3 and trend["ready"] == 0
    assert trend["window_reasons"] == {"quotes": 2, "unrecorded": 1}
    assert trend["quote_reasons"] == {"volume": 1}
    run["themes"][1]["quote_gaps"]["000001"] = "missing"
    assert _trend(run)["quote_reasons"] == {"conflict": 1}
    run["themes"][2]["members"] = [{"code": "000001"}]
    assert _trend(run)["window_reasons"]["incomplete"] == 1


def test_trend_uses_each_days_streaks_and_a_strictly_adjacent_price_pair():
    run = _run()
    run["stocks"][0].update(streak=2, price_fen=1040)
    fields = dict(open_fen=950, low_fen=940, high_fen=980, close_fen=980, volume_shares=1800)
    previous = dict(fields, date="2026-12-14", source="eastmoney", observed_at="2026-12-14T16:00:00")
    current = dict(fields, date="2026-12-15", source="tencent", observed_at="2026-12-15T16:00:00",
                   close_fen=1040, high_fen=1040)
    quotes = {"000001": [previous, current, dict(current, date="2026-12-16")]}
    assert _trend(run, quotes)["sources"] == {"unknown": 1}
    current["comparison_history"] = {"2026-12-14": dict(fields)}
    matched = _trend(run, quotes)
    assert matched["same"] == 0 and matched["sources"] == {"matched": 1}
    previous["volume_shares"] += 1
    assert _trend(run, quotes)["sources"] == {"conflict": 1}
    previous["source"] = "tencent"
    assert _trend(run, quotes)["sources"] == {"conflict": 1}
    assert _trend(run, quotes)["same"] == 0
    result = _overview(run, {"000001": {"price_status": "ok", "bars": [previous, current]}})
    assert result["mixed_count"] == 0 and result["same_conflict_count"] == 1
    assert result["history_conflicts"][0]["fields"]["volume_shares"] == {"original": 1801, "comparison": 1800}
    previous["volume_shares"] -= 1
    assert _trend(run, quotes)["same"] == 1
    days = ["2026-12-14", "2026-12-15", "2026-12-16"]
    prior, today = coverage_trend([run, _run()], quotes, days, calendar_ok=True)["days"]
    assert prior["same"] == 1 and today["same"] is None
    current["close_fen"] += 1
    assert _trend(run, quotes)["sources"] == {"missing": 1}
    current["close_fen"] -= 1
    previous["date"] = "2026-12-11"
    assert _trend(run, quotes)["sources"] == {"missing": 1}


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


def test_same_source_history_diagnostics_include_broken_stocks_without_reclassifying_them():
    run = _run()
    fields = dict(open_fen=100, high_fen=110, low_fen=90, close_fen=105, volume_shares=7000)
    bars = [dict(fields, date="2026-12-14", source="eastmoney", observed_at="2026-12-14T16:00:00"),
            dict(fields, date="2026-12-15", source="eastmoney", observed_at="2026-12-15T16:00:00",
                 comparison_history={"2026-12-14": dict(fields, volume_shares=7001)})]
    original = deepcopy((run, bars))
    result = _overview(run, {"000002": {"price_status": "ok", "bars": bars}})
    assert result["history_conflicts"][0]["code"] == "000002"
    assert result["history_conflicts"][0]["fields"]["volume_shares"] == {"original": 7000, "comparison": 7001}
    assert not result["streak_sources"] and result["price_mismatch"] == 0
    assert (run, bars) == original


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
