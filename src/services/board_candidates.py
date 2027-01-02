"""Deterministic post-close study selection. No database, clock, network or D+1 input."""

from collections import Counter, defaultdict, deque
from datetime import datetime, time, timedelta, timezone
from math import isfinite

from src.services.board_prices import history_match, same_source_history_conflicts
from src.services.board_outcome import pool_conflict

_SHANGHAI = timezone(timedelta(hours=8))
_MAIN = ("000", "001", "002", "003", "600", "601", "603", "605")
_TIERS = {"龙头候选": 0, "并列龙头候选": 0, "补涨候选": 1, "梯队前排": 2}
_TOTAL, _PER_THEME = 5, 2
_HISTORY_FIELDS = {"open_fen": "开盘（分）", "high_fen": "最高（分）", "low_fen": "最低（分）",
                   "close_fen": "收盘（分）", "volume_shares": "成交量（股）"}


def _local(stamp):
    if stamp:
        dt = datetime.fromisoformat(stamp)
        if dt.tzinfo:
            return dt.astimezone(_SHANGHAI)
    return None


def _closed_by(stamp, session, day):
    """Historical bars can be acquired later, but not before close or after D."""
    if not stamp:
        return False
    seen = str(stamp.date())
    return session <= seen <= day and (session < seen or stamp.time() >= time(15))


def _verified_pool(run, day):
    source = run["sources"]["closed"]
    stamp = _local(run.get("observed_at"))
    fetched = _local(source.get("observed_at")) if source.get("observed_at") else stamp
    if (source.get("status") != "ok" or not _closed_by(stamp, run["trade_date"], day)
            or not _closed_by(fetched, run["trade_date"], day) or fetched > stamp):
        return False
    for stock in run["stocks"]:
        if stock["pool"] == "closed" and stock.get("observed_at"):
            seen = _local(stock["observed_at"])
            if not _closed_by(seen, run["trade_date"], day) or seen > stamp:
                return False
    return True


def _market(count):
    if count is None:
        return "涨停家数未知"
    if count < 30:
        return "涨停不足 30 家"
    if count < 60:
        return "涨停 30–59 家"
    if count < 100:
        return "涨停 60–99 家"
    return "涨停至少 100 家"


def _positive(value):
    return type(value) is int and value > 0


def _closed(run):
    if not run:
        return {}
    return {s["code"]: s for s in run["stocks"] if s["pool"] == "closed"}


def _comparable(stock, bar):
    return (stock and bar and stock.get("first_seal") and _positive(stock.get("streak"))
            and stock.get("price_fen") == bar["close_fen"] and bar["high_fen"] > bar["low_fen"]
            and _positive(bar.get("volume_shares")) and bar.get("full_day", True)
            and not stock.get("resumed") and not bar.get("resumed"))


def _acceleration(stocks, bars, evidence):
    today, yesterday, _ = stocks
    if today.get("streak") == 1:
        return "首板不适用"
    if same_source_history_conflicts([b for b in bars if b]):
        return "未知"

    def step(i):
        s, prev = stocks[i:i + 2]
        b, ref = bars[i:i + 2]
        if (not _comparable(s, b) or not _comparable(prev, ref) or s.get("break_count") is None
                or s["streak"] != prev["streak"] + 1):
            return None
        if b["source"] != ref["source"]:
            if any(v["source"] != bars[0]["source"] and history_match(bars[0], v) != "matched"
                   for v in (b, ref)):
                return None
            evidence.append(f'按 {bars[0]["source"]} 同批历史核对成交量，跨来源日线的开高低收与成交量均一致。')
        v, base = b["volume_shares"], ref["volume_shares"]
        evidence.append(f'{b["date"]} 首封 {s["first_seal"]}，上一交易日 {prev["first_seal"]}，'
                        f'全日量 {v:,} / {base:,} 股（{v / base:.2%}），加速阈值 ≤ 80%。')
        return s["break_count"] == 0 and s["first_seal"] < prev["first_seal"] and v * 5 <= base * 4

    accelerated = step(0)
    if accelerated is None:
        return "未知"
    if not accelerated:
        return "未加速"
    if yesterday.get("break_count") is None:
        return "未知"
    if yesterday["break_count"] > 0:
        evidence.append(f'昨日开板 {yesterday["break_count"]} 次。')
        return "分歧后首次加速"
    if yesterday["streak"] == 1:
        return "单日加速"
    prior = step(1)
    if prior is None:
        return "未知"
    return "连续缩量加速" if prior else "单日加速"


def _window(theme, bars, dates, code, cutoff):
    """Only compare matched closes without reference-price discontinuities."""
    window = theme.get("return_window") or {}
    start, change = window.get("start"), window.get("change_pct")
    if (not dates or start not in dates[:-1] or window.get("end") != dates[-1]
            or type(change) not in (float, int) or not isfinite(change)):
        return None
    values = [bars.get(d) for d in dates[dates.index(start):]]
    if (not all(values)
            or same_source_history_conflicts(values)
            or any(b["source"] != values[-1]["source"] and history_match(values[-1], b) != "matched"
                   for b in values[:-1])
            or not all(_positive(b["close_fen"]) for b in values)
            or any(b.get("pre_close_fen") != a["close_fen"] for a, b in zip(values, values[1:]))):
        return None
    gain = values[-1]["close_fen"] / values[0]["close_fen"] - 1
    if window.get("source") == "tencent":
        prices = window.get("prices", {})
        stamp = _local(window.get("quote_at"))
        if (len(values) != 2 or not stamp or not _closed_by(stamp, dates[-1], dates[-1]) or stamp > cutoff
                or prices.get(code) != [values[-1]["close_fen"], values[0]["close_fen"]]
                or set(prices) != {m["code"] for m in theme["members"]}
                or not all(_positive(p) and _positive(r) for p, r in prices.values())):
            return None
        actual = sum((p - r) / r for p, r in prices.values()) * 100 / len(prices)
        if abs(actual - change) > 1e-8:
            return None
        return (f'{start} 至 {dates[-1]} 个股 {gain:+.2%}，腾讯收盘快照 · {len(prices)} 只成分等权 '
                f'{change:+.2f}%，相差 {gain * 100 - change:+.2f} 个百分点。')
    return f'{start} 至 {dates[-1]} 个股 {gain:+.2%}，题材 {change:+.2f}%。'


def _events(items, cutoff):
    """Only explicitly linked, public events can outrank vendor-only explanations."""
    references, labels, conflict = set(), [], False
    for item in items:
        seen = _local(item.get("first_seen_at"))
        published = _local(item.get("published_at"))
        if not seen or seen > cutoff or (published and published > seen):
            continue
        if item.get("conflict"):
            conflict = True
        if not item.get("url") or not item.get("source"):
            continue
        tags = [t for t in (item.get("themes") or []) if t]
        if item["kind"] == "attribution" and item["source"] == "同花顺" and tags:
            labels.append((seen, tags))
        elif (item["kind"] in {"announcement", "news"} and published and published.date() == cutoff.date()
              and published.time() <= time(15) and item.get("title")):
            references.update(tags)
    return references, min(labels)[1] if labels else [], conflict


def _choose_theme(themes, groups, references, tags):
    def order(t):
        count = (groups.get("m" + t["id"], {}).get("counts") or [None])[-1]
        direct = t["name"] in references or t["id"] in references
        return (-(count is not None and count >= 3), -direct, -(t["name"] in tags),
                -(count if count is not None else -1), t["id"])

    if themes:
        chosen = min(themes, key=order)
        return "m" + chosen["id"], chosen["name"], chosen
    if tags:
        return "r" + tags[0], "归因 · " + tags[0], {}
    return "", "题材待核实", {}


def _qualification(stock, series, dates, cutoff, reasons, evidence):
    """Conservative research scope. A matching percentage move alone never establishes eligibility."""
    quote = stock.get("closing_quote")
    if not quote:
        return stock.get("eligible"), stock.get("limit_up_fen")
    stamp = _local(quote.get("quote_at"))
    if (not dates or not _closed_by(stamp, dates[-1], dates[-1]) or stamp > cutoff
            or quote.get("source") != "tencent" or quote.get("name") != stock["name"]
            or quote.get("close_fen") != stock.get("price_fen")):
        reasons.append("收盘报价时间、名称或价格与档案不符")
        return None, None
    ref, limit = quote["pre_close_fen"], quote.get("limit_up_fen")
    if not all(_positive(v) for v in (limit, ref, quote.get("limit_down_fen"))):
        return None, None
    evidence.append(f'腾讯行情 {stamp:%H:%M:%S} · 参考昨收 {ref / 100:.2f} 元，涨停限价 {limit / 100:.2f} 元。')
    if (quote.get("security") != "GP-A" or limit != (ref * 110 + 50) // 100
            or quote["limit_down_fen"] != (ref * 90 + 50) // 100 or quote["low_fen"] < quote["limit_down_fen"]
            or stock["name"].upper().startswith(("N", "C", "XD", "XR", "DR"))):
        return False, limit
    bar = series.get(dates[-1])
    if (not bar or bar.get("pre_close_fen") != ref
            or any(bar.get(k) != quote[k] for k in ("open_fen", "high_fen", "low_fen", "close_fen"))):
        reasons.append("参考昨收或日线与腾讯快照不一致")
        return None, limit
    if len(dates) < 6 or not all(_positive(series.get(d, {}).get("volume_shares")) for d in dates[-6:]):
        reasons.append("缺少当日及此前五个交易日连续成交记录")
        return None, limit
    if series[dates[-2]]["close_fen"] != ref:
        reasons.append("参考昨收与前一收盘不符，需核对除权等价格变化")
        return None, limit
    evidence.append("当日及此前五个交易日均有成交，上下限价与普通主板样本规则相符。")
    return True, limit


def _checks(stock, series, dates, cutoff, reasons, evidence):
    code, name = stock["code"], stock["name"].upper()
    bar = series.get(dates[-1]) if dates else None
    eligible, limit = _qualification(stock, series, dates, cutoff, reasons, evidence)
    if not code.startswith(_MAIN) or "ST" in name or "退" in name or eligible is False:
        reasons.append("不属于当日合资格的沪深普通主板样本")
    elif eligible is not True:
        reasons.append("上市及交易资格未核实")
    else:
        evidence.append("符合普通主板练习样本条件。")
    if not _positive(limit):
        reasons.append("缺少当日实际涨停限价")
    elif stock.get("price_fen") != limit or (bar and bar["high_fen"] != limit):
        reasons.append(f"收盘价或最高价与实际涨停限价 {limit} 分不符")
    elif bar:
        evidence.append(f"收盘价与实际涨停限价一致，均为 {limit} 分。")
    if not bar or bar["close_fen"] != stock.get("price_fen"):
        reasons.append("当日日线缺失、过期或与封板池冲突")
    elif bar["high_fen"] == bar["low_fen"]:
        reasons.append("一字板")
    else:
        evidence.append(f'日内高低价 {bar["high_fen"]} / {bar["low_fen"]} 分，非一字。')
    if not _positive(stock.get("streak")):
        reasons.append("连板数未知")
    if not stock.get("first_seal"):
        reasons.append("首封时间未知")
    if not _positive(stock.get("amount_yuan")):
        reasons.append("成交额缺失")
    breaks = stock.get("break_count")
    if type(breaks) is not int or breaks < 0:
        reasons.append("开板次数未知")
    elif breaks > 1:
        reasons.append(f"开板 {breaks} 次，超过 1 次")
    else:
        evidence.append(f"开板 {breaks} 次，要求 ≤ 1 次。")
    if stock.get("first_seal") and stock.get("streak") and stock.get("amount_yuan"):
        evidence.append(f'{stock["streak"]} 板，首封 {stock["first_seal"]}，成交额 {stock["amount_yuan"]:,} 元。')


def _rank(result, stocks, keys, priority):
    queues = [deque() for _ in range(3)]
    for code in sorted(priority, key=priority.get):
        queues[_TIERS[result[code]["role"]]].append(code)

    counts, chosen = Counter(), []
    while any(queues):
        for queue in queues:
            while queue:
                code = queue.popleft()
                row, key = result[code], keys[code]
                if counts[key] >= _PER_THEME:
                    row["reasons"].append(f"同题材 {_PER_THEME} 个名额已满")
                elif len(chosen) >= _TOTAL:
                    row["reasons"].append(f"全市场 {_TOTAL} 个名额已满")
                else:
                    counts[key] += 1
                    chosen.append(code)
                    row.update(selected=True, rank=len(chosen))
                    break

    for code in chosen:
        near = [(abs(stocks[c]["streak"] - stocks[code]["streak"]), c)
                for c, row in result.items() if keys[c] == keys[code] and len(row["reasons"]) == 1
                and _positive(stocks[c].get("streak"))]
        distance, contrast = min(near, default=(2, None))
        if distance <= 1:
            result[code]["contrast"] = contrast


def screen(current, insights, previous=None, older=None) -> dict[str, dict]:
    """Screen one frozen detail using only evidence available by that Shanghai day.

    Optional verified inputs are stock.eligible (ordinary main-board session),
    stock.limit_up_fen (actual limit), theme.return_window (start and end session
    dates, change_pct), and exact event theme names/IDs. Never infer these from
    observed percentage moves. Archived daily bars are whole-session by contract.
    """
    day = current["trade_date"]
    observed = _local(current.get("observed_at"))
    source = current["sources"]["closed"]
    ready = not current.get("is_backfill") and _verified_pool(current, day)
    dates, ids = insights["dates"], insights["run_ids"]
    if (not dates or dates != sorted(set(dates)) or dates[-1] != day
            or len(ids) != len(dates) or ids[-1] != current["id"]):
        dates = []
    stocks = _closed(current)
    valid = bool(ready and dates and current["closed"] == len(stocks))
    groups = {g["key"]: g for g in insights["groups"]} if valid else {}

    def history(run, offset):
        if not run or len(dates) < offset or run["trade_date"] != dates[-offset] or run["id"] != ids[-offset]:
            return {}
        origin = run["sources"]["closed"]
        if not _verified_pool(run, day) or origin.get("source") != source.get("source"):
            return {}
        return {code: stock for code, stock in _closed(run).items()
                if not pool_conflict(stock, run["trade_date"], run.get("observed_at"))}

    prior, before = history(previous, 2), history(older, 3)
    themes, items = defaultdict(list), defaultdict(list)
    for t in current["themes"]:
        if t.get("collected_at"):
            collected = _local(t["collected_at"])
            if not valid or not _closed_by(collected, day, day) or collected > observed:
                continue
        for member in t["members"]:
            if member["code"] in stocks:
                themes[member["code"]].append(t)
    for item in current["items"]:
        items[item["code"]].append(item)

    bars, late = defaultdict(dict), set()
    for code, series in insights["stocks"].items():
        if not valid or series["price_status"] != "ok":
            continue
        for bar in series["bars"]:
            if bar["date"] not in dates:
                continue
            seen = _local(bar.get("observed_at"))
            if not _closed_by(seen, bar["date"], day) or not bar.get("full_day", True):
                late.add(code)
                continue
            bars[code][bar["date"]] = bar

    result, keys, priority = {}, {}, {}
    for code, stock in sorted(stocks.items()):
        reasons, evidence = [], []
        if not valid:
            reasons.append("盘后快照过期、补录或行情版本不一致")
        if code in current["sources"].get("broken", {}).get("overlap", []):
            reasons.append("涨停池与炸板池冲突")
        conflict = pool_conflict(stock, day, current.get("observed_at"))
        if conflict:
            reasons.append("池价冲突：" + conflict["reason"])
        series = bars[code]
        history_conflicts = same_source_history_conflicts(series.values())
        if history_conflicts:
            reasons.append("同源历史量价冲突，保留原值，候选资格待核实")
            for issue in history_conflicts:
                values = "、".join(f'{_HISTORY_FIELDS[k]} 原值 {v["original"]} / 同批历史 {v["comparison"]}'
                                  for k, v in issue["fields"].items())
                evidence.append(f'{issue["source"]} {issue["anchor_date"]} 核对 '
                                f'{issue["previous_date"]}：{values}。')
        _checks(stock, series, dates if valid else [], observed, reasons, evidence)
        recent = [series.get(dates[-n]) if len(dates) >= n else None for n in (1, 2, 3)]
        acceleration = _acceleration([stock, prior.get(code), before.get(code)], recent, evidence)
        if acceleration == "连续缩量加速":
            reasons.append("连续缩量加速")
        elif acceleration == "未知":
            reasons.append("缺少可比的连续封板记录或全日量，加速状态未知")

        refs, tags, conflict = _events(items[code], observed) if valid else (set(), [], False)
        key, name, theme = _choose_theme(themes[code] if valid else [], groups, refs, tags)
        keys[code] = key
        group = groups.get(key, {})
        count = (group.get("counts") or [None])[-1]
        direct = bool(theme and (theme["id"] in refs or name in refs))
        if not theme:
            reasons.append("缺少当日真实题材成分证据")
        elif not theme["complete"] or theme.get("expected") != len(theme["members"]) or count is None:
            reasons.append("题材成分或涨停家数未核齐")
        elif count < 3:
            reasons.append(f"题材仅 {count} 只涨停，要求至少 3 只")
        else:
            evidence.append(f"{name} 已核实 {count} 只涨停，要求至少 3 只。")
        if conflict:
            reasons.append("事件证据存在冲突")
        if direct:
            evidence.append("有收盘前已公开且与题材关联的事件。")
        if tags:
            evidence.append("同花顺归因 · " + "、".join(tags) + ("。" if direct else "，待公司证据。"))
        elif not direct:
            reasons.append("缺少收盘前可核对的关联事件或明确的供应商归因")
        window = _window(theme, series, dates, code, observed)
        if window:
            evidence.append(window)
        else:
            reasons.append("缺少可比的个股与题材同窗收益")

        roles = group.get("roles", {})
        role = roles.get(code, {}) if late.isdisjoint(roles) else {}
        if role.get("leader") and role["leader"] not in prior:
            role = {}
        label = role.get("label", "待核实")
        if role.get("basis"):
            evidence.append(role["basis"])
        if theme and group.get("note"):
            evidence.append(group["note"])
        if stock.get("streak") == 1:
            relay = "首板观察，尚无连续封板记录"
        elif (code in prior and _positive(prior[code].get("streak"))
              and stock.get("streak") == prior[code]["streak"] + 1):
            relay = f'昨日 {prior[code]["streak"]} 板 → 今日 {stock["streak"]} 板'
        else:
            relay = "昨日封板或连续板数未核实"
        evidence.append(f"接力记录 · {relay}。")
        if label not in _TIERS:
            reasons.append("未核实龙头、补涨或梯队前排角色")
        if not reasons:
            priority[code] = (-int(direct), -int(bool(tags)), stock["break_count"],
                              stock["first_seal"], -stock["amount_yuan"], code)
        result[code] = {"selected": False, "rank": None, "acceleration": acceleration,
                        "market": _market(current["closed"] if ready else None), "role": label, "theme": name,
                        "relay": relay, "window": window, "theme_key": key, "theme_closed": count if theme else None,
                        "reasons": reasons, "evidence": evidence, "contrast": None}
        if history_conflicts:
            result[code]["history_conflicts"] = history_conflicts

    _rank(result, stocks, keys, priority)
    return result
