"""Verified A-share closing pools. Keep missing fields distinct from zero."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re

from data_provider.market_sentiment import PROVIDER, LimitPoolUnavailable, fetch_limit_pool_rows


_SHANGHAI = timezone(timedelta(hours=8))


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return None if cleaned in ("", "-", "--", "未知") else cleaned


def _number(value: object) -> Decimal | None:
    if type(value) not in (int, float, str):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and 0 <= result <= 10**18 else None


def _integer(value: object) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number == number.to_integral_value() else None


def _price(value: object, *, ths: bool) -> int | None:
    """THS prices are yuan. Eastmoney prices are thousandths of a yuan."""
    number = _number(value)
    if number is None or number <= 0:
        return None
    fen = number * 100 if ths else number / 10
    return int(fen) if fen == fen.to_integral_value() else None


def _time(value: object, day: date, *, ths: bool) -> str | None:
    if value in (None, "", "-", "--", 0, "0"):
        return None
    try:
        if ths:
            stamp = datetime.fromtimestamp(int(value), _SHANGHAI)
            if stamp.date() != day:
                raise ValueError("Timestamp outside requested session")
        else:
            clock = str(value).strip()
            if re.fullmatch(r"[0-9]{5,6}", clock):
                stamp = datetime.strptime(clock.zfill(6), "%H%M%S")
            else:
                stamp = datetime.strptime(clock, "%H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise LimitPoolUnavailable("Invalid seal time or trade date") from exc
    return stamp.strftime("%H:%M:%S")


def _ths_streak(value: object) -> int | None:
    if value == "首板":
        return 1
    # "5天3板" does not determine the current consecutive run.
    match = re.fullmatch(r"([1-9][0-9]{0,2})天\1板", str(value))
    return int(match[1]) if match else None


def _normalize(row: dict, day: date, kind: str, *, ths: bool) -> dict:
    closed = kind == "closed"
    name = _text(row.get("name" if ths else "n"))
    if not name:
        raise LimitPoolUnavailable(f"{kind} pool missing stock name")
    first = _time(row.get("first_limit_up_time" if ths else "fbt"), day, ths=ths)
    last = _time(row.get("last_limit_up_time" if ths else "lbt"), day, ths=ths)
    if ths and not first:
        raise LimitPoolUnavailable("THS pool missing dated first seal")
    if first and last and last < first:
        raise LimitPoolUnavailable("Last seal precedes first seal")
    turnover = _number(row.get("turnover_rate" if ths else "hs"))
    streak = _ths_streak(row.get("high_days")) if ths else row.get("lbc")
    return {
        "code": row["code" if ths else "c"],
        "name": name,
        "industry": _text(row.get("industry" if ths else "hybk")),
        "streak": streak if closed else None,
        "first_seal": first,
        "last_seal": last,
        "break_count": _integer(row.get("open_num" if ths else "zbc")),
        "price_fen": _price(row.get("latest" if ths else "p"), ths=ths),
        "amount_yuan": _integer(row.get("turnover" if ths else "amount")),
        "turnover_pct": float(turnover) if turnover is not None else None,
        "seal_yuan": _integer(row.get("order_amount" if ths else "fund")) if closed else None,
        "reason": _text(row.get("reason_type")) if ths else None,
        **({"observed_at": row["observed_at"], "source_url": row["source_url"]} if ths else {}),
    }


def fetch_pool(trade_date: date, kind: str) -> dict:
    """Fetch exactly one supplier's complete list. Never archive a wrong-date Eastmoney echo."""
    if kind not in ("closed", "broken"):
        raise ValueError("Expected closed or broken pool")
    try:
        raw = fetch_limit_pool_rows(kind, trade_date)
        rows = [_normalize(row, trade_date, kind, ths=False) for row in raw]
    except LimitPoolUnavailable as primary:
        # THS supplies per-stock timestamps for older sessions. Reuse its checked, paginated loader.
        from data_provider.board_news import fetch_ths_rows

        try:
            raw = fetch_ths_rows(trade_date, broken=kind == "broken")
            if not raw:
                raise LimitPoolUnavailable("Empty THS pool cannot verify the session")
            rows = [_normalize(row, trade_date, kind, ths=True) for row in raw]
        except ValueError as secondary:
            raise LimitPoolUnavailable(f"{kind} pool unavailable: {primary}, THS: {secondary}") from secondary
        return {
            "source": "ths",
            "url": raw[0]["source_url"],
            "trade_date": trade_date.isoformat(),
            "rows": rows,
            "fallback_reason": str(primary),
        }
    return {
        "source": PROVIDER,
        "url": "https://quote.eastmoney.com/ztb/detail",
        "trade_date": trade_date.isoformat(),
        "rows": rows,
    }
