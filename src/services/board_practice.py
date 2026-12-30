"""Freeze an archived decision card, then independently resolve the next exchange session."""

from datetime import date, datetime, time
from hashlib import sha256
import json

from src.core.trading_calendar import get_market_now, get_next_trading_date
from src.repositories import board_archive as archive, board_practice as book
from src.services import board_candidates, board_insights, board_outcome
from src.storage import to_utc_naive_datetime


RULE_VERSION = "close-v2"
CLOSE = time(15, 30)
PREOPEN = time(9, 15)
QUOTE_FIELDS = ("date", "open_fen", "high_fen", "low_fen", "close_fen", "volume_shares", "source",
                "pre_close_fen", "observed_at", "reference_source", "reference_observed_at")
STOCK_FIELDS = ("code", "name", "streak", "price_fen", "first_seal", "last_seal", "break_count", "industry",
                "turnover_pct", "amount_yuan", "seal_yuan")


class PracticeError(Exception):
    def __init__(self, key, message, status=409):
        self.key, self.message, self.status = key, message, status
        super().__init__(message)


def _closed(day, now):
    return day < now.date() or (day == now.date() and now.time() >= CLOSE)


def days(session):
    now = get_market_now("cn")
    versions = archive.history(session, limit=None)
    return [{"run_id": v["id"], "trade_date": v["trade_date"], "is_backfill": v["is_backfill"],
             "quality": v["quality"]} for v in versions
            if v["closed"] is not None and _closed(date.fromisoformat(v["trade_date"]), now)
            and datetime.fromisoformat(v["observed_at"]) <= now]


def _context(run, now):
    day = date.fromisoformat(run["trade_date"])
    if not _closed(day, now) or datetime.fromisoformat(run["observed_at"]) > now:
        raise PracticeError("not_closed", "该版本尚未完成盘后归档。")
    target = get_next_trading_date("cn", day)
    before_open = target and (now.date() < target or (now.date() == target and now.time() < PREOPEN))
    plan = not run["is_backfill"] and before_open
    return {
        "trade_date": str(day), "run_id": run["id"], "version": RULE_VERSION, "is_backfill": run["is_backfill"],
        "next_date": str(target) if target else None, "mode": "plan" if plan else "replay",
    }


def visible_evidence(current):
    """Allow historical backfills only through the selected batch's recorded cutoff."""
    cutoff = datetime.fromisoformat(current["observed_at"])
    for item in current["items"]:
        if datetime.fromisoformat(item["first_seen_at"]) > cutoff:
            continue
        if item.get("published_at"):
            published = datetime.fromisoformat(item["published_at"]).astimezone(archive.SHANGHAI)
            if published > cutoff or str(published.date()) > current["trade_date"]:
                continue
        yield item


def sheet(session, run_id):
    """Allowlist only D-day evidence. Do not resolve the target pool or return later announcements."""
    current = archive.detail(session, run_id)
    if current is None:
        raise PracticeError("unknown_run", "找不到该复盘版本。", 404)
    context = _context(current, get_market_now("cn"))
    current["items"] = list(visible_evidence(current))
    insights = board_insights.build(session, current, practice=True)
    ids = insights["run_ids"]
    previous = archive.detail(session, ids[-2]) if len(ids) > 1 and ids[-2] else None
    older = archive.detail(session, ids[-3]) if len(ids) > 2 and ids[-3] else None
    choices = board_candidates.screen(current, insights, previous, older)
    reasons = {i["code"]: i for i in current["items"] if i["kind"] == "attribution"}
    cards = []
    for stock in current["stocks"]:
        if stock["pool"] != "closed":
            continue
        code = stock["code"]
        series = insights["stocks"][code]
        attribution = reasons.get(code, {})
        choice = choices[code]
        if choice["theme"] == "题材待核实" and attribution.get("themes"):
            choice["theme"] = "归因 · " + attribution["themes"][0]
        groups = [{"name": g["name"], "key": g["key"], "kind": g["key"][0], "counts": g["counts"], "stage": g["stage"],
                   "note": g["note"], "position": g["roles"][code]}
                  for g in insights["groups"] if code in g["roles"]]
        card = {
            **context, **{k: stock.get(k) for k in STOCK_FIELDS}, "screen": choice,
            "reason": attribution.get("summary"), "source": attribution.get("source"),
            "closing_quote": stock.get("closing_quote"),
            "dates": insights["dates"], "trail": series["trail"], "groups": groups, "run_ids": ids,
            "bars": [{k: b.get(k) for k in QUOTE_FIELDS} for b in series["bars"]],
        }
        conflict = board_outcome.pool_conflict(stock, current["trade_date"], current["observed_at"])
        if conflict:
            card["pool_conflict"] = conflict
        card["fingerprint"] = sha256(book.encode(card).encode()).hexdigest()
        cards.append(card)
    cards.sort(key=lambda c: (c["screen"]["rank"] or 100, -(c["streak"] or 0), c["first_seal"] or "99", c["code"]))
    return {**context, "cards": cards}


def _attempt(session, attempt_id):
    row = session.get(book.Attempt, attempt_id)
    if row is None:
        raise PracticeError("unknown_attempt", "找不到这条练习记录。", 404)
    return row


def detail(session, attempt_id):
    return book.describe(_attempt(session, attempt_id), session.get(book.Outcome, attempt_id))


def save(session, decision):
    """Rebuild server-side and fail closed if the displayed facts changed in the meantime."""
    row = book.by_key(session, decision["request_id"])
    if not row:
        view = sheet(session, decision["run_id"])
        if not view["next_date"]:
            raise PracticeError("calendar_missing", "交易日历不可用，暂不能确定核验日期。")
        card = next((c for c in view["cards"] if c["code"] == decision["code"]), None)
        if card is None:
            raise PracticeError("unknown_stock", "该股不在本次收盘涨停池内。", 404)
        if card["fingerprint"] != decision["fingerprint"]:
            raise PracticeError("stale_card", "资料或练习时段已变化，请刷新核对后重新提交。")
        now = get_market_now("cn")
        if card["mode"] == "plan" and now >= datetime.combine(
                date.fromisoformat(card["next_date"]), PREOPEN, tzinfo=archive.SHANGHAI):
            raise PracticeError("stale_card", "已进入次日竞价时段，请刷新后按历史回看保存。")
        row = book.save(session, decision, card, now)
    if json.loads(row.decision) != decision:
        raise PracticeError("request_conflict", "该提交编号已用于另一份判断。")
    return detail(session, row.id)


def reveal(session, attempt_id, *, accept_unknown=False):
    row = _attempt(session, attempt_id)
    if session.get(book.Outcome, row.id):
        return detail(session, row.id)
    now = get_market_now("cn")
    if not _closed(row.next_date, now):
        raise PracticeError("not_due", f"请等到 {row.next_date} 15:30 后的收盘归档。")
    if get_next_trading_date("cn", row.trade_date) != row.next_date:
        raise PracticeError("calendar_changed", "次交易日日历无法核实，暂不揭晓。")
    target = archive.preferred([r for r in archive.history(session, day=row.next_date, limit=None)
                                if datetime.fromisoformat(r["observed_at"]) <= now])
    if not target or target["closed"] is None:
        raise PracticeError("missing_target", f"{row.next_date} 的收盘池未就绪，不能用其他日期代替。")
    run = archive.detail(session, target["id"])
    bars = archive.daily_bars(session, [row.code], [row.next_date]).get(row.code, [])
    bar = bars[0] if bars and datetime.fromisoformat(bars[0]["observed_at"]) <= now else None
    result = board_outcome.evaluate(json.loads(row.snapshot), run, bar)
    if result["status"] == "unknown" and target["broken"] is None:
        raise PracticeError("partial_target", "次日未封池缺失，补齐后可以重试。")
    if (result["status"] == "unknown" and not bar and row.mode == "plan" and not accept_unknown
            and not any(s["code"] == row.code for s in run["stocks"])):
        raise PracticeError("awaiting_quote", "次日未入两池，尚缺成交记录。可等待补采后重试，或按不可判定锁定。")
    book.save_result(session, row.id, target["id"], {**result, "version": RULE_VERSION}, now)
    return detail(session, attempt_id)


def review(session, attempt_id, tag, note):
    row = _attempt(session, attempt_id)
    if not session.get(book.Outcome, row.id) and json.loads(row.decision)["call"] != "skip":
        raise PracticeError("not_revealed", "揭晓后才可填写复盘记录。")
    row.tag, row.note = tag, note
    row.reviewed_at = to_utc_naive_datetime(get_market_now("cn"))
    session.flush()
    return detail(session, attempt_id)


def history(session, *, anonymous=False):
    items = book.history(session, anonymous=anonymous)
    return {"items": items, "summary": board_outcome.summarize(items)}


def mistakes(session):
    """Return a private first-call index without personal notes or next-day details."""
    items = []
    for attempt in book.first_attempts(session):
        grade = board_outcome.grade_call(attempt)
        bias = None
        if grade == "wrong":
            bias = "missed" if attempt["call"] == "no" else "overestimated"
        item = {k: attempt[k] for k in (
            "id", "name", "code", "trade_date", "mode", "theme", "streak", "role", "tag",
            "reason", "invalidation", "repeats",
        )}
        items.append(dict(item, grade=grade, bias=bias))
    return {"items": items}


def _locked_first(session, attempt_id):
    row = _attempt(session, attempt_id)
    if not book.is_first(session, row):
        raise PracticeError("not_first", "请选择同一交易日、同一股票的首次判断。")
    outcome = session.get(book.Outcome, attempt_id)
    if not outcome or json.loads(outcome.result)["status"] not in ("promoted", "broken", "not_closed"):
        raise PracticeError("not_graded", "仅能重做已揭晓且有明确结果的首答。")
    return row, outcome


def _retry_card(row):
    # Use the saved market snapshot verbatim, never a newly rebuilt sheet or the personal decision.
    card = json.loads(row.snapshot)
    card.pop("fingerprint", None)
    card.update(mode="replay", retry_of=row.id)
    card["fingerprint"] = sha256(book.encode(card).encode()).hexdigest()
    return card


def retry_question(session, attempt_id):
    row, _ = _locked_first(session, attempt_id)
    return _retry_card(row)


def retry(session, attempt_id, decision):
    """Insert a replay and its inherited, immutable outcome in a single transaction."""
    first, outcome = _locked_first(session, attempt_id)
    card = _retry_card(first)
    if any(decision[k] != card[k] for k in ("code", "run_id", "fingerprint")):
        raise PracticeError("stale_card", "首答卡片不匹配，请重新打开这道题。")
    request = dict(decision, retry_of=first.id)
    now = get_market_now("cn")
    row = book.save(session, request, card, now)
    if json.loads(row.decision) != request:
        raise PracticeError("request_conflict", "该提交编号已用于另一份判断。")
    book.save_result(session, row.id, outcome.run_id, json.loads(outcome.result), now)
    return {"first": detail(session, first.id), "retry": detail(session, row.id)}
