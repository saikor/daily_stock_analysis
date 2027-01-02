"""Synthetic close snapshots exercising study filters and stable quotas (B09–B12)."""

from copy import deepcopy
import json
import random

import pytest

from src.services.board_candidates import screen

_DATES = ["2026-05-11", "2026-05-12", "2026-05-13"]
_D = _DATES[-1]


def _stamp(day=_D, clock="16:00"):
    return f"{day}T{clock}:00+08:00"


def _fixture(size=1):
    runs = [{"id": i, "trade_date": d, "observed_at": _stamp(d), "stocks": [], "items": [], "themes": [],
             "sources": {"closed": {"source": "fixture", "status": "ok"}}, "is_backfill": False}
            for i, d in enumerate(_DATES, 1)]
    old, prev, cur = runs
    info = {"dates": _DATES.copy(), "run_ids": [1, 2, 3], "stocks": {}, "groups": []}
    for g in range(size):
        key, name = f"test_{g}", f"题材{g}"
        members, roles = [], {}
        for i, (label, streak) in enumerate([("龙头候选", 3), ("补涨候选", 1), ("梯队前排", 2)]):
            code = str(600000 + g * 10 + i)
            members.append({"code": code, "name": code})
            roles[code] = {"label": label, "basis": f"样本 {code}"}
            series = []
            for n, (day, volume, price, first) in enumerate(zip(
                    _DATES, [125, 100, 80], [1000, 1100, 1210], ["10:00", "09:50", "09:40"])):
                series.append({"date": day, "source": "fixture", "observed_at": _stamp(day),
                               "open_fen": price - 10, "close_fen": price, "high_fen": price, "low_fen": price - 10,
                               "pre_close_fen": [909, 1000, 1100][n], "volume_shares": volume})
                if streak + n > 2:
                    runs[n]["stocks"].append({
                        "code": code, "name": code, "pool": "closed", "streak": streak + n - 2,
                        "first_seal": f"{first}:0{i}", "break_count": [0, 2, 0][n], "price_fen": price,
                        "amount_yuan": 30000, "eligible": True, "limit_up_fen": price,
                    })
            info["stocks"][code] = {"price_status": "ok", "bars": series}
            cur["items"].append({"code": code, "kind": "attribution", "source": "同花顺", "themes": [name, "标签"],
                                 "first_seen_at": _stamp(), "published_at": None, "url": "https://example.org"})
        cur["themes"].append({"id": key, "name": name, "complete": True, "expected": 3, "members": members,
                              "return_window": {"start": _DATES[0], "end": _D, "change_pct": 3}})
        info["groups"].append({"key": "m" + key, "name": name, "counts": [1, 2, 3], "roles": roles})
    for run in runs:
        run["closed"] = len(run["stocks"])
        run["stocks"].append({"code": "600099", "pool": "broken"})
    return cur, info, prev, old


def _reason(row, text):
    return any(text in x for x in row["reasons"])


@pytest.mark.parametrize("source", ["eastmoney", "tencent"])
@pytest.mark.parametrize("anchor_index", [1, 2])
def test_same_source_history_conflict_blocks_candidate_without_replacing_volume(source, anchor_index):
    args = _fixture()
    bars = args[1]["stocks"]["600000"]["bars"]
    for bar in bars:
        bar["source"] = source
    previous, anchor = bars[anchor_index - 1:anchor_index + 1]
    anchor["comparison_history"] = {previous["date"]: {
        k: previous[k] for k in ("open_fen", "high_fen", "low_fen", "close_fen", "volume_shares")}}
    assert screen(*args)["600000"]["selected"]
    anchor["comparison_history"][previous["date"]]["volume_shares"] += 1
    original = deepcopy(args)
    row = screen(*args)["600000"]
    assert not row["selected"] and row["rank"] is None
    assert row["acceleration"] == "未知" and row["window"] is None
    assert _reason(row, "同源历史量价冲突")
    assert row["history_conflicts"][0]["fields"]["volume_shares"] == {
        "original": previous["volume_shares"], "comparison": previous["volume_shares"] + 1}
    assert args == original


def test_acceleration_threshold_prior_divergence_and_continuation():
    cur, info, prev, old = args = _fixture()
    bars = info["stocks"]["600000"]["bars"]
    base = screen(*args)["600000"]
    assert base["acceleration"] == "分歧后首次加速"
    assert base["selected"] and base["rank"] == 1 and base["contrast"] == "600002"
    assert any("80.00%" in x for x in base["evidence"])
    bars[-1]["volume_shares"] = 81
    assert screen(*args)["600000"]["acceleration"] == "未加速"
    bars[-1]["volume_shares"] = 80
    prev["stocks"][0]["break_count"] = 0
    assert screen(cur, info, prev)["600000"]["acceleration"] == "未知"
    row = screen(*args)["600000"]
    assert row["acceleration"] == "连续缩量加速" and not row["selected"]
    assert _reason(row, "连续缩量")
    old["stocks"][0]["first_seal"] = "09:45:00"
    assert screen(*args)["600000"]["acceleration"] == "单日加速"


@pytest.mark.parametrize("patch", [
    {"full_day": False}, {"source": "other"}, {"volume_shares": None}, {"resumed": True},
    {"observed_at": _stamp("2026-05-14")}, {"observed_at": _stamp(_DATES[1], "11:30")},
    {"date": "2026-05-14"},
])
def test_unknown_for_incomparable_volume_or_lookahead(patch):
    cur, info, prev, old = args = _fixture()
    info["stocks"]["600000"]["bars"][1].update(patch)
    row = screen(*args)["600000"]
    assert row["acceleration"] == "未知" and not row["selected"]


def test_distinct_failures_do_not_overwrite_observed_role():
    cur, info, prev, old = args = _fixture()
    cur["stocks"][0].update(break_count=2, eligible=None, price_fen=1208)
    info["stocks"]["600000"]["bars"][-1].update(open_fen=1208, high_fen=1208, low_fen=1208, close_fen=1208)
    row = screen(*args)["600000"]
    assert row["role"] == "龙头候选" and not row["selected"]
    assert all(_reason(row, r) for r in ("开板 2 次", "交易资格", "一字", "限价 1210 分"))
    cur["observed_at"] = _stamp(_D, "11:30")
    assert _reason(screen(*args)["600000"], "过期")
    cur["observed_at"] = _stamp()
    info["run_ids"][-1] += 1
    assert _reason(screen(*args)["600000"], "版本不一致")


def test_live_shape_no_implied_limit_or_invented_index():
    cur, info, prev, old = args = _fixture()
    for s in cur["stocks"][:-1]:
        del s["eligible"], s["limit_up_fen"]
    del cur["themes"][0]["return_window"]
    cur["themes"][0]["change_pct"] = 4.2
    result = screen(*args)
    assert set(result) == {"600000", "600001", "600002"}
    assert all(not row["selected"] and row["rank"] is row["contrast"] is None for row in result.values())
    assert all(_reason(result["600000"], r) for r in ("交易资格", "限价", "同窗收益"))
    assert result["600000"]["market"] == "涨停不足 30 家"


def test_unverified_membership_and_event_boundaries():
    cur, info, prev, old = args = _fixture()
    notice = dict(cur["items"][0], kind="announcement", source="公告", published_at=_stamp(_D, "15:01"), title="订单")
    cur["items"][0] = notice
    assert _reason(screen(*args)["600000"], "关联事件")
    notice["published_at"] = _stamp(_D, "08:30")
    assert screen(*args)["600000"]["selected"]
    notice["first_seen_at"] = _stamp("2026-05-14")
    assert _reason(screen(*args)["600000"], "关联事件")
    cur["themes"] = []
    rows = screen(*args)
    assert rows["600000"]["theme"] == "题材待核实"
    assert rows["600001"]["theme"] == "归因 · 题材0"
    assert not any(r["selected"] for r in rows.values())
    assert any("待公司证据" in line for line in rows["600001"]["evidence"])


def test_round_robin_quotas_contrast_and_permutation_invariance():
    cur, info, prev, old = args = _fixture(3)
    extra = cur["themes"][1]
    extra["members"].append(deepcopy(cur["themes"][0]["members"][0]))
    extra["expected"] = 4
    info["groups"][1]["counts"][-1] = 4
    info["groups"][1]["roles"]["600000"] = {"label": "梯队前排"}
    original = deepcopy(args)
    result = screen(*args)
    assert original == args
    ranked = sorted((r["rank"], code) for code, r in result.items() if r["selected"])
    assert ranked == list(enumerate(["600000", "600001", "600012", "600010", "600021"], 1))
    assert _reason(result["600002"], "同题材") and _reason(result["600020"], "全市场")
    assert result["600000"]["theme"] == "题材0" and len(result) == 9
    rng = random.Random(42)
    for _ in range(100):
        for seq in [cur["stocks"], prev["stocks"], old["stocks"], cur["themes"], cur["items"], info["groups"]]:
            rng.shuffle(seq)
        for t in cur["themes"]:
            rng.shuffle(t["members"])
        assert json.dumps(screen(*args)) == json.dumps(result)


def test_role_revision_order_and_no_mutation_of_prior_result():
    cur, info, prev, old = args = _fixture(2)
    cur["items"].append(dict(cur["items"][3], kind="announcement", title="题材1", published_at=_stamp(_D, "09:00")))
    frozen = screen(*args)
    assert frozen["600010"]["rank"] == 1
    info["groups"][1]["roles"]["600010"]["label"] = "首板"
    revised = screen(*args)
    assert frozen["600010"]["rank"] == 1 and not revised["600010"]["selected"]
    assert revised["600000"]["rank"] == 1


def test_history_and_source_must_refer_to_the_intended_full_sessions():
    cur, info, prev, old = args = _fixture()
    cur["themes"][0]["collected_at"] = _stamp("2026-05-14")
    assert screen(*args)["600000"]["theme"] == "归因 · 题材0"
    del cur["themes"][0]["collected_at"]
    prev["sources"]["closed"]["source"] = "other"
    assert screen(*args)["600000"]["acceleration"] == "未知"
    prev["sources"]["closed"]["source"] = "fixture"
    prev["observed_at"] = _stamp("2026-05-14")
    info["groups"][0]["roles"]["600001"]["leader"] = "600000"
    row = screen(*args)["600001"]
    assert not row["selected"] and row["role"] == "待核实"
    prev["observed_at"] = _stamp(_DATES[1])
    cur["sources"]["closed"]["observed_at"] = _stamp(_DATES[1])
    assert _reason(screen(*args)["600000"], "过期")
    assert screen(*args)["600000"]["market"] == "涨停家数未知"


def test_thresholds_unaligned_returns_and_conflicting_events():
    cur, info, prev, old = args = _fixture()
    info["groups"][0]["counts"][-1] = 2
    cur["themes"][0]["return_window"]["end"] = "2026-05-14"
    cur["items"][0]["conflict"] = True
    row = screen(*args)["600000"]
    assert all(_reason(row, text) for text in ("至少 3 只", "同窗收益", "证据存在冲突"))
    cur["themes"][0]["return_window"]["end"] = _D
    info["stocks"]["600000"]["bars"][-1]["pre_close_fen"] = 1050
    assert _reason(screen(*args)["600000"], "同窗收益")
    cur["items"][0]["first_seen_at"] = _stamp(_D, "16:01")
    assert _reason(screen(*args)["600000"], "关联事件")


def test_breaks_then_seal_time_then_amount_then_code():
    cur, info, prev, old = args = _fixture(2)
    first, second = cur["stocks"][0], cur["stocks"][3]
    assert screen(*args)["600000"]["rank"] == 1
    second["amount_yuan"] += 1
    assert screen(*args)["600010"]["rank"] == 1
    first["first_seal"] = "09:35:00"
    assert screen(*args)["600000"]["rank"] == 1
    first["break_count"] = 1
    assert screen(*args)["600010"]["rank"] == 1


def test_uses_actual_insights_roles_without_promoting_unverified_laggards():
    from src.services.board_insights import analyze

    cur, info, prev, old = _fixture()
    for run in (old, prev, cur):
        run["broken"] = 1
    quotes = {code: data["bars"] for code, data in info["stocks"].items()}
    historical = analyze([old, prev, cur], quotes, _DATES)
    result = screen(cur, historical, prev, old)
    assert result["600000"]["role"] == "龙头候选" and result["600000"]["selected"]
    assert result["600001"]["role"] == "后封首板" and not result["600001"]["selected"]
    assert result["600000"]["contrast"] == "600002"
