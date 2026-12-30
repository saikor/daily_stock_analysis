"""Explain closing-pool rotations using only the selected day and earlier sessions."""

from collections import defaultdict
from datetime import date, timedelta

from src.repositories import board_archive as repo
from src.services import board_revisions
from src.services.board_outcome import pool_conflict
from src.services.market_sentiment import SentimentCalendarUnavailable, trading_sessions
from src.services.board_quality import coverage_trend, overview


def _snapshot(run):
    """A missing concept is unknown. An absent tag is zero only with full attribution."""
    if run is None:
        return None
    stocks = {s["code"]: s for s in run["stocks"]}
    conflicts = {s["code"]: issue for s in run["stocks"]
                 if (issue := pool_conflict(s, run.get("trade_date"), run.get("observed_at")))}
    groups, names, verified = defaultdict(set), {}, set()
    for t in run["themes"]:
        key = "m" + t["id"]
        names[key] = t["name"]
        groups[key] = {m["code"] for m in t["members"]} & stocks.keys()
        if t["complete"] and t.get("expected") == len(t["members"]) and not run["is_backfill"]:
            verified.add(key)
    tagged = set()
    for item in run["items"]:
        code = item["code"]
        if item["kind"] != "attribution" or code not in stocks or stocks[code]["pool"] != "closed":
            continue
        for tag in item.get("themes") or []:
            if tag:
                names["r" + tag] = tag
                groups["r" + tag].add(code)
                tagged.add(code)
    return {"id": run["id"], "stocks": stocks, "groups": groups, "names": names, "verified": verified,
            "conflicts": conflicts,
            "closed": run["closed"], "broken": run["broken"], "full_tags": len(tagged) == run["closed"],
            "source": run["sources"]["closed"].get("source")}


def _members(snapshot, key, pool="closed"):
    if not snapshot:
        return []
    return [snapshot["stocks"][code] for code in sorted(snapshot["groups"].get(key, ()))
            if snapshot["stocks"][code]["pool"] == pool]


def _count(snapshot, key):
    if not snapshot or snapshot["closed"] is None:
        return None
    if not (snapshot["full_tags"] if key.startswith("r") else key in snapshot["verified"]):
        return None
    if any(s["code"] in snapshot["conflicts"] for s in _members(snapshot, key)):
        return None
    return len(_members(snapshot, key))


def _outcome(snapshot, code):
    if snapshot:
        stock = snapshot["stocks"].get(code)
        if stock is not None:
            if code in snapshot["conflicts"]:
                return "池价冲突"
            if stock["pool"] == "broken":
                return "未封"
            return f'{stock["streak"]}板' if stock["streak"] else "封板"
        if snapshot["closed"] is not None and snapshot["broken"] is not None:
            return "未入池"
    return "未知"


def _stage(counts):
    if len(counts) < 2 or None in counts[-2:]:
        return "缺少可比记录"
    previous, now = counts[-2:]
    if previous >= 3 and now * 2 <= previous:
        return "退潮观察"
    if now >= 3 and len(counts) >= 3 and counts[-3] in (0, 1) and previous <= 1:
        return "启动观察"
    if now >= 3 and now >= previous + 2:
        return "扩散"
    if now < previous:
        return "收缩"
    if now > previous:
        return "增加"
    return "持平"


def _lag_return(bars, dates):
    # Six consecutive closes before the review day, with all five reference prices checked.
    if len(dates) < 7:
        return None
    by_day = {b["date"]: b for b in bars}
    window = [by_day.get(d) for d in dates[-7:-1]]
    if not all(window) or len({b["source"] for b in window}) != 1:
        return None
    if any(b["pre_close_fen"] != prev["close_fen"] for prev, b in zip(window, window[1:])):
        return None
    return window[-1]["close_fen"] / window[0]["close_fen"] - 1


def _bucket(stock, bars):
    """Match observed rounded price moves, without inferring a legal limit from a ticker."""
    if not bars or not bars[-1]["pre_close_fen"] or "ST" in stock["name"].upper():
        return None
    last = bars[-1]
    for move in (10, 20):
        if (last["pre_close_fen"] * (100 + move) + 50) // 100 == last["close_fen"]:
            return move
    return None


def _role(label, basis, leader=None, gap=None):
    return {"label": label, "basis": basis, "leader": leader, "gap_pp": gap}


def _rank(peers, roles, previous, series, dates):
    if any(not s["streak"] or not s["first_seal"] for s in peers):
        return "缺板数或首封时间"
    top = max(s["streak"] for s in peers)
    leaders = []
    for s in peers:
        if s["streak"] == top and top >= 2:
            later = sum(x["first_seal"] > s["first_seal"] for x in peers)
            roles[s["code"]] = _role("梯队前排", f"同档最高 {top} 板，另有 {later} 只首封更晚。")
            if later >= 2:
                leaders.append(s)
    if not leaders:
        return "缺少至少二板且有两只更晚首封的同档前排"
    for s in leaders:
        roles[s["code"]]["label"] = "并列龙头候选" if len(leaders) > 1 else "龙头候选"
    if len(leaders) > 1:
        return "多只符合，暂不判断补涨"
    lead = leaders[0]
    code = lead["code"]
    yesterday = previous["stocks"].get(code) if previous else None
    if previous and code in previous["conflicts"]:
        yesterday = None
    ref = _lag_return(series[code]["bars"], dates)
    if ref is not None and yesterday and yesterday.get("price_fen") != series[code]["bars"][-2]["close_fen"]:
        ref = None
    for s in peers:
        if s["streak"] != 1 or s["first_seal"] <= lead["first_seal"]:
            continue
        other = s["code"]
        if not yesterday or yesterday["pool"] != "closed":
            roles[other] = _role("后封首板", "前排昨日封板未核实。", code)
            continue
        value = _lag_return(series[other]["bars"], dates)
        if value is None or ref is None:
            roles[other] = _role("后封首板", "缺连续五日可比收盘与参考昨收，无法核验补涨。", code)
            continue
        gap = round((ref - value) * 100, 8)
        difference = "不足 10" if gap < 10 and round(gap, 2) == 10 else f"{gap:.2f}"
        roles[other] = _role("补涨候选" if gap >= 10 else "后封首板",
                             f'{lead["name"]} {lead["first_seal"]} 先封，本股 {s["first_seal"]}。'
                             f'截至昨日五日涨幅分别为 {ref:.2%}、{value:.2%}，差 {difference} 个百分点。',
                             code, gap)
    return f'{lead["name"]} 符合前排条件，先封不证明带动'


def _roles(key, closed, broken, verified, previous, series, dates):
    roles = {s["code"]: _role("炸板未封", "盘中触及，收盘未能封住。") for s in broken}
    earliest = []
    if closed and all(s["first_seal"] for s in closed):
        first = min(s["first_seal"] for s in closed)
        earliest = [s["code"] for s in closed if s["first_seal"] == first]
    for s in closed:
        label = "最早首封" if s["code"] in earliest else "首板" if s["streak"] == 1 else "封板"
        basis = f'首封 {s["first_seal"] or "未知"}，开板次数 {s["break_count"] if s["break_count"] is not None else "未知"}。'
        roles[s["code"]] = _role(label, basis)
    if key.startswith("r"):
        note = "同花顺归因按完整关键词统计。仅比较首封顺序，不据此认定龙头或补涨。"
    elif not verified:
        note = "名单或涨停池不全，暂不判定地位。"
    else:
        buckets = defaultdict(list)
        for s in closed:
            buckets[_bucket(s, series[s["code"]]["bars"])].append(s)
        if None in buckets:
            note = "部分股票缺少已核对的涨幅档位，暂不判断龙头和补涨。"
        else:
            notes = [f"{k}% 档 · {_rank(peers, roles, previous, series, dates)}" for k, peers in buckets.items()]
            note = "。".join(notes) or "当日没有收盘涨停的已采成分股。"
    return roles, earliest, note


def _group(key, name, snapshots, series, dates):
    current = snapshots[-1]
    previous = snapshots[-2] if len(snapshots) > 1 else None
    counts = [_count(s, key) for s in snapshots]
    closed = _members(current, key)
    broken = _members(current, key, "broken")
    yesterday = [
        {"code": s["code"], "name": s["name"], "streak": s["streak"], "outcome": _outcome(current, s["code"])}
        for s in sorted(_members(previous, key), key=lambda s: -(s["streak"] or 0))
        if s["code"] not in previous["conflicts"]
    ]
    verified = counts[-1] is not None
    conflicts = current["conflicts"]
    roles, earliest, note = _roles(key, [s for s in closed if s["code"] not in conflicts],
                                   [s for s in broken if s["code"] not in conflicts],
                                   verified, previous, series, dates)
    for stock in closed + broken:
        if stock["code"] in conflicts:
            roles[stock["code"]] = _role("池价冲突", conflicts[stock["code"]]["reason"] + "，保留原池，封板状态待核实。")
    firsts = None
    if verified and all(s["streak"] for s in closed):
        firsts = sum(s["streak"] == 1 for s in closed)
    return {"key": key, "name": name, "counts": counts, "stage": _stage(counts), "note": note,
            "broken": len(broken) if (key in current["verified"] and current["broken"] is not None
                                      and not any(s["code"] in conflicts for s in broken)) else None,
            "firsts": firsts, "earliest": earliest, "yesterday": yesterday, "roles": roles}


def analyze(runs, quotes, sessions):
    """Aligned runs may contain missing sessions. Never bridge a gap with an older observation."""
    snapshots = [_snapshot(v) for v in runs]
    current = snapshots[-1]
    dates = sessions[-len(runs):]
    series = {}
    for code, stock in current["stocks"].items():
        bars = sorted((b for b in quotes.get(code, ()) if b["date"] in sessions), key=lambda b: b["date"])
        quote = stock.get("closing_quote")
        if (bars and quote and bars[-1].get("pre_close_fen") is None and bars[-1]["date"] == dates[-1]
                and all(bars[-1][k] == quote[k] for k in ("open_fen", "high_fen", "low_fen", "close_fen"))):
            bars[-1] = dict(bars[-1], pre_close_fen=quote["pre_close_fen"], reference_source=quote["source"],
                            reference_observed_at=quote["quote_at"])
        status = "ok"
        if not bars or bars[-1]["date"] != dates[-1] or not stock.get("price_fen"):
            status = "missing"
        elif bars[-1]["close_fen"] != stock["price_fen"]:
            status = "mismatch"
        series[code] = {"trail": [_outcome(s, code) for s in snapshots],
                        "bars": bars if status == "ok" else [], "price_status": status}
    names = dict(current["names"])
    if len(runs) > 1 and snapshots[-2]:
        for k, name in snapshots[-2]["names"].items():
            if k.startswith("r") and len(_members(snapshots[-2], k)) >= 3:
                names.setdefault(k, name)
    groups = [_group(k, n, snapshots, series, sessions) for k, n in names.items()]
    groups.sort(key=lambda g: (-(g["counts"][-1] or 0), -len(g["yesterday"]), g["name"]))
    return {"version": 1, "dates": dates, "run_ids": [s["id"] if s else None for s in snapshots],
            "mixed_sources": len({s["source"] for s in snapshots if s}) > 1, "groups": groups, "stocks": series,
            "quality_overview": overview(runs[-1], series, dates, runs)}


def build(session, current, *, practice=False):
    """Generate a read-only retrospective view. Prefer a single usable revision per earlier day."""
    end = date.fromisoformat(current["trade_date"])
    try:
        days = trading_sessions(end - timedelta(days=65), end)[-20:]
    except SentimentCalendarUnavailable:
        days = []
    calendar_ok = bool(days and days[-1] == end)
    if not calendar_ok:
        days = [end]
    runs = []
    trend_runs = []
    for day in days[-10:-1]:
        versions = repo.history(session, day=day, limit=None)
        if practice:
            versions = [v for v in versions if v["observed_at"] <= current["observed_at"]]
        header = repo.preferred(versions)
        runs.append(repo.detail(session, header["id"]) if header else None)
        if not practice:
            # A later repair can win the report's general ranking. Measure natural collection separately.
            natural = repo.preferred([v for v in versions if not v["is_backfill"]])
            trend_runs.append(repo.detail(session, natural["id"])
                              if natural and header["is_backfill"] else runs[-1])
    codes = {s["code"] for s in current["stocks"]}
    codes.update(s["code"] for run in trend_runs if run and not run["is_backfill"]
                 for s in run["stocks"] if s["pool"] == "closed" and (s.get("streak") or 0) >= 2)
    quotes = repo.daily_bars(session, sorted(codes), days)
    if practice:
        # Bars are collected immediately after the run. Later-day repairs belong only in retrospective reports.
        for code, records in quotes.items():
            quotes[code] = [b for b in records if b["observed_at"][:10] <= current["trade_date"]]
            for bar in quotes[code]:
                if bar.get("reference_observed_at", "")[:10] > current["trade_date"]:
                    bar.update(pre_close_fen=None, reference_source=None, reference_observed_at=None)
    result = analyze([*runs, current], quotes, [str(d) for d in days])
    if not practice:
        result["revision"] = board_revisions.build(session, current)
        result["coverage_trend"] = coverage_trend(
            [*trend_runs, current], quotes, [str(d) for d in days], calendar_ok=calendar_ok,
        )
    return result
