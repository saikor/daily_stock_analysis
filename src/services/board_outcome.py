"""Grade the next session's seal, independently of fills or investment returns."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP


def _positive(value):
    return type(value) is int and value > 0


def pool_conflict(stock, day, observed_at=None):
    """Describe a frozen pool/limit contradiction; never infer or repair the pool."""
    quote = stock.get("closing_quote") or {}
    pool = stock.get("pool")
    close, limit = quote.get("close_fen"), quote.get("limit_up_fen")
    if (pool not in ("closed", "broken") or quote.get("source") != "tencent"
            or not stock.get("name") or quote.get("name") != stock["name"]
            or not all(_positive(v) for v in (close, limit, stock.get("price_fen")))
            or close != stock["price_fen"]):
        return None
    try:
        stamp = datetime.fromisoformat(quote["quote_at"])
        if not stamp.tzinfo:
            return None
        local = stamp.astimezone(timezone(timedelta(hours=8)))
        if str(local.date()) != str(day) or local.time() < time(15):
            return None
        if observed_at:
            cutoff = datetime.fromisoformat(observed_at)
            if not cutoff.tzinfo or stamp > cutoff:
                return None
    except (KeyError, TypeError, ValueError):
        return None
    if (close == limit) == (pool == "closed"):
        return None
    reason = ("原炸板池记录的收盘价等于涨停限价" if pool == "broken"
              else "原涨停池记录的收盘价不等于涨停限价")
    return dict(code=stock["code"], name=stock["name"], pool=pool, reason=reason,
                price_fen=stock["price_fen"], limit_up_fen=limit,
                quote_at=quote["quote_at"], source=quote["source"])


def _result(reason, status="unknown", *, source=None, stock=None):
    stock = stock or {}
    return {
        "status": status, "reason": reason, "source": source, "tradability": "unknown",
        "streak": stock.get("streak") if status == "promoted" else None,
        "first_seal": stock.get("first_seal"), "break_count": stock.get("break_count"),
        "open_pct": None, "high_pct": None, "close_pct": None, "one_price": None,
    }


def _session_matches(card, target):
    try:
        day = date.fromisoformat(card["trade_date"])
        following = date.fromisoformat(card["next_date"])
    except (KeyError, TypeError, ValueError):
        return False
    return (day < following and day.weekday() < 5 and following.weekday() < 5
            and target is not None and target.get("trade_date") == following.isoformat())


def _pool_result(card, target, stock):
    """An archive may discard conflicting broken rows but retain their codes in 'overlap'."""
    code = card["code"]
    sources = target.get("sources", {})
    for name in ("closed", "broken"):
        info = sources.get(name, {})
        if info.get("status") == "conflict" and (not info.get("overlap") or code in info["overlap"]):
            return _result("次日涨停和炸板记录冲突。")
    pool = stock.get("pool") if stock else None
    if stock and pool not in ("closed", "broken"):
        return _result("次日股票池类别不明。")
    required = (pool,) if stock else ("closed", "broken")
    for name in required:
        if target.get(name) is None or sources.get(name, {}).get("status") != "ok":
            return _result("次日股票池缺档，无法核实。")
        if target[name] != sum(row.get("pool") == name for row in target["stocks"]):
            return _result("次日股票池条数不一致。")
    if not stock:
        # Absence is still provisional until the quote independently proves trading.
        return None
    source = sources[pool].get("source")
    conflict = pool_conflict(stock, target.get("trade_date"), target.get("observed_at"))
    if conflict:
        return _result("次日池价冲突：" + conflict["reason"] + "，封板结果待核实。", source=source, stock=stock)
    if pool == "broken":
        if stock.get("streak") is not None:
            return _result("炸板记录与连板数冲突。", source=source)
        return _result("次日盘中触板，收盘未封住。", "broken", source=source, stock=stock)
    previous, current = card.get("streak"), stock.get("streak")
    if not _positive(previous) or not _positive(current):
        return _result("次日封板，但前后连板数不明，无法确认晋级。", source=source, stock=stock)
    if current != previous + 1:
        return _result("次日封板，但连板数与前日不衔接。", source=source, stock=stock)
    return _result(f"次日收盘封住，{previous} 板晋级 {current} 板。", "promoted", source=source, stock=stock)


def _valid_bar(card, bar):
    if not bar or bar.get("date") != card["next_date"] or bar.get("code", card["code"]) != card["code"]:
        return False
    opening, high, low, close = (bar.get(f"{field}_fen") for field in ("open", "high", "low", "close"))
    return (all(_positive(v) for v in (opening, high, low, close))
            and low <= opening <= high and low <= close <= high)


def evaluate(card: dict, target: dict, bar: dict | None) -> dict:
    """Use only the caller's exact next trading date. A valid pool can stand without a bar."""
    if not _session_matches(card, target) or not card.get("code") or target.get("stocks") is None:
        return _result("缺少对应的次交易日档案。")
    rows = [row for row in target["stocks"] if row["code"] == card["code"]]
    if len(rows) > 1:
        return _result("次日有多条封板记录，无法确认。")
    stock = rows[0] if rows else None
    result = _pool_result(card, target, stock)
    if result and result["status"] == "unknown":
        return result
    valid = _valid_bar(card, bar)
    traded = valid and _positive(bar.get("volume_shares"))
    if result is None:
        if not traded or not bar.get("source"):
            return _result("次日未入两池，缺少可靠的成交记录。")
        result = _result("次日有成交，未入涨停池或炸板池。", "not_closed", source=bar["source"])
    else:
        if not valid:
            result["reason"] += "缺少可核实的次日日线，涨幅未知。"
            return result
        source = result["source"]
        price = stock.get("price_fen")
        if bar.get("volume_shares") == 0:
            return _result("次日零成交量与触板记录冲突。", source=source)
        if price is not None and price != bar["close_fen"]:
            return _result("次日收盘价与股票池不一致，涨幅未知。", source=source)
        if (bar["high_fen"] == bar["close_fen"]) != (result["status"] == "promoted"):
            return _result("次日最高价与收盘价不支持该封板记录。", source=source)
        if not traded or not _positive(price):
            result["reason"] += "次日成交量或收盘价无法核实，涨幅未知。"
            return result

    reference = bar.get("pre_close_fen")
    if not _positive(reference) or not _positive(card.get("price_fen")):
        result["reason"] += "缺少昨收或前日收盘价，涨幅未知。"
    elif reference != card["price_fen"]:
        note = "昨收与前日收盘价不符，可能除权除息，涨幅未知。"
        if result["status"] == "not_closed":
            return _result(note, source=result["source"])
        result["reason"] += note
    else:
        for field in ("open", "high", "close"):
            move = Decimal((bar[f"{field}_fen"] - reference) * 100) / reference
            result[f"{field}_pct"] = float(move.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    result["one_price"] = bar["high_fen"] == bar["low_fen"]
    return result


def _counts():
    return dict.fromkeys(("total", "unique", "pending", "skip", "unknown", "graded", "correct", "wrong", "repeats"), 0)


def grade_call(attempt):
    if attempt["call"] == "skip":
        return "skip"
    if attempt["outcome"] is None:
        return "pending"
    status = attempt["outcome"]["status"]
    if status not in ("promoted", "broken", "not_closed"):
        return "unknown"
    return "correct" if (attempt["call"] == "yes") == (status == "promoted") else "wrong"


def summarize(attempts: list[dict]) -> dict:
    """First call wins globally, including skips. Redos remain visible in their own mode and groups."""
    overall = _counts()
    modes = {"plan": _counts(), "replay": _counts()}
    groups = {field: {} for field in ("theme", "streak", "role", "acceleration", "market", "tag")}
    seen = set()
    for attempt in sorted(attempts, key=lambda a: a["id"]):
        key = attempt["trade_date"], attempt["code"]
        grade = "repeats" if key in seen else grade_call(attempt)
        seen.add(key)
        buckets = [overall, modes[attempt["mode"]]]
        for field, grouped in groups.items():
            label = str(attempt.get(field) or "").strip() or ("未标记" if field == "tag" else "未知")
            if label not in grouped:
                grouped[label] = _counts()
            buckets.append(grouped[label])
        for counts in buckets:
            counts["total"] += 1
            counts[grade] += 1
            if grade != "repeats":
                counts["unique"] += 1
            if grade in ("correct", "wrong"):
                counts["graded"] += 1
    return {"overall": overall, "by_mode": modes, "groups": groups}
