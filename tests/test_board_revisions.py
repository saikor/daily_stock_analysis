"""Earlier evidence must stay isolated and incomplete lists must not imply removals."""

from copy import deepcopy

import pytest

from src.services.board_revisions import compare


def _run():
    return dict(id=11, trade_date="2026-12-17", observed_at="2026-12-17T16:40:00+08:00", is_backfill=False,
                stocks=[dict(code="600001", name="样本")], items=[], themes=[],
                sources={"news": {"status": "ok"}, "themes": {"source": "test", "status": "ok"}})


def _later(run):
    return dict(deepcopy(run), id=12, observed_at="2026-12-17T21:40:00+08:00")


def _item(title, *, kind="announcement", url="https://example.org/detail/1"):
    return dict(code="600001", source="test", kind=kind, url=url, title=title, themes=["A"],
                first_seen_at="2026-12-17T16:39:00+08:00", published_at=None, summary="内容")


def _theme(*codes):
    return {"id": "id", "name": "概念", "expected": len(codes), "complete": True,
            "members": [{"code": c, "name": c} for c in codes]}


def test_first_snapshot_cannot_look_forward_or_cross_days():
    old = _run()
    assert compare(None, old) is None
    with pytest.raises(ValueError):
        compare(_later(old), old)
    with pytest.raises(ValueError):
        compare(old, dict(_later(old), trade_date="2026-12-18"))
    assert compare(old, dict(old, id=12))["previous_id"] == old["id"]


def test_corrected_article_and_attribution_keep_both_versions():
    old = _run()
    old["items"] = [_item("原题"), _item("归因", kind="attribution")]
    new = _later(old)
    new["items"][0].update(title="更正", first_seen_at=new["observed_at"])
    new["items"][1].update(summary="更新", themes=["B"], url="https://example.org/page2")
    new["items"].append(_item("原题", url="https://example.org/detail/2"))
    result = compare(old, new)
    assert result["counts"] == {"new": 1, "not_seen": 0, "revised": 2, "news": 2, "attribution": 1}
    changes = result["stocks"][0]["changes"]
    article = next(c for c in changes if c["after"]["title"] == "更正")
    assert article["before"]["title"] == "原题" and article["before"]["published_at"] is None
    assert article["before"]["first_seen_at"] != article["after"]["first_seen_at"]
    assert old["items"][1]["themes"] == ["A"]


def test_no_fictitious_revision_on_page_change_reordering_or_time_drift():
    old = _run()
    old["items"] = [_item("原题"), _item("归因", kind="attribution")]
    new = _later(old)
    new["items"][0]["published_at"] = "2026-12-17T15:03:00.020+08:00"
    new["items"][1]["url"] += "?page=2"
    new["items"].reverse()
    assert not compare(old, new)["stocks"]


def test_absence_source_switch_and_pool_changes_are_not_retractions():
    old = _run()
    old["items"] = [_item("原题")]
    new = _later(old)
    new["sources"]["news"]["status"] = "unavailable"
    new.update(items=[], stocks=[])
    result = compare(old, new)
    assert result["coverage"]["news"] == ["ok", "unavailable"]
    assert result["pool_changed"] and not result["stocks"][0]["in_current"]
    assert result["counts"]["not_seen"] == 1
    new["items"] = [dict(_item("新题"), source="another")]
    assert compare(old, new)["counts"]["revised"] == 0


def test_theme_changes_require_two_complete_lists_and_matching_source():
    old = _run()
    old["themes"] = [_theme("000001", "000002")]
    new = _later(old)
    new["themes"] = [_theme("000002", "000003")]
    delta, = compare(old, new)["themes"]
    assert delta["added"][0]["code"] == "000003"
    assert delta["not_seen"][0]["code"] == "000001"
    new["sources"]["themes"]["source"] = "different"
    assert {v["status"] for v in compare(old, new)["themes"]} == {"new", "not_seen"}


@pytest.mark.parametrize("patch", [{"complete": False}, {"expected": 3}])
def test_missing_member_observations_do_not_invent_entrants(patch):
    old = _run()
    old["themes"] = [dict(_theme("000001"), **patch)]
    new = _later(old)
    new["themes"] = [_theme("000001", "000002")]
    delta, = compare(old, new)["themes"]
    assert delta["status"] == "coverage" and delta["added"] == delta["not_seen"] == []


def test_ambiguous_news_is_not_matched_by_title():
    old = _run()
    old["items"] = [_item("甲", kind="news"), _item("乙", kind="news")]
    new = _later(old)
    new["items"] = [_item("丙", kind="news")]
    result = compare(old, new)["counts"]
    assert result["revised"] == 0 and result["new"] == 1 and result["not_seen"] == 2
