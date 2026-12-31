"""Bounded closing quotes for the selected pools and their complete concepts."""

from datetime import datetime, time
import re
from time import sleep

import requests

from data_provider.board_daily import _units, supports_daily
from data_provider.tencent_fetcher import TencentFetcher, _to_tencent_symbol
from src.core.trading_calendar import get_market_now


def _parse(content, symbols, day, now, *, intraday=False, rejected=None, details=None):
    result, seen = {}, set()
    if rejected is None:
        rejected = {}

    def reject(code, category, reason, field=None, value=None):
        rejected[code] = category
        if details is not None:
            detail = {"reason": reason}
            if field:
                detail.update(field=field, value=" ".join(str(value).split())[:48])
            details[code] = detail

    for symbol, payload in re.findall(r'v_((?:sh|sz|bj)\d{6})="([^"\r\n]*)";', content.decode("gb18030")):
        code = symbol[2:]
        if symbol not in symbols:
            continue
        if code in seen:
            result.pop(code, None)
            reject(code, "duplicate", "duplicate")
            continue
        seen.add(code)
        fields = payload.split("~")
        if len(fields) < 62:
            reject(code, "invalid", "fields", "field_count", len(fields))
            continue
        if fields[2] != code:
            reject(code, "invalid", "symbol", "code", fields[2])
            continue
        if not re.fullmatch(r"\d{14}", fields[30]):
            reject(code, "invalid", "timestamp", "quote_at", fields[30])
            continue
        try:
            stamp = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=now.tzinfo)
        except ValueError:
            reject(code, "invalid", "timestamp", "quote_at", fields[30])
            continue
        values = {}
        for field, i, scale in (("close", 3, 100), ("reference", 4, 100), ("open", 5, 100),
                                ("high", 33, 100), ("low", 34, 100), ("limit_up", 47, 100),
                                ("limit_down", 48, 100), ("volume", 6, 1)):
            try:
                values[field] = _units(fields[i], scale)
            except ValueError:
                reject(code, "invalid", "number", field, fields[i])
                break
        if len(values) != 8:
            continue
        close, ref, opening, high, low, upper, lower, volume = values.values()
        if stamp.date() != day or stamp > now:
            reject(code, "date", "future" if stamp > now else "date", "quote_at", fields[30])
            continue
        if not volume or (not intraday and stamp.time() < time(15)):
            reject(code, "volume" if not volume else "early", "volume" if not volume else "early",
                   "volume" if not volume else "quote_at", fields[6] if not volume else fields[30])
            continue
        missing = next((field for field in ("close", "reference", "open", "high", "low") if not values[field]), None)
        if missing:
            index = {"close": 3, "reference": 4, "open": 5, "high": 33, "low": 34}[missing]
            reject(code, "invalid", "price", missing, fields[index])
            continue
        if not low <= close <= high or not low <= opening <= high:
            reject(code, "invalid", "ohlc")
            continue
        if not fields[1].strip():
            reject(code, "invalid", "name", "name", fields[1])
            continue
        rejected.pop(code, None)
        if details is not None:
            details.pop(code, None)
        result[code] = dict(source="tencent", quote_at=stamp.isoformat(), name=fields[1].strip(),
                            security=fields[61].strip(), pre_close_fen=ref, open_fen=opening,
                            high_fen=high, low_fen=low, limit_up_fen=upper, limit_down_fen=lower)
        result[code]["price_fen" if intraday else "close_fen"] = close
    return result


def watch_quotes(codes, day):
    """One user-initiated batch. Only accept known mainland equity codes from saved cards."""
    if not 1 <= len(codes) <= 20 or not all(map(supports_daily, codes)):
        raise ValueError("Invalid watch list")
    symbols = [_to_tencent_symbol(c) for c in codes]
    response = requests.get(TencentFetcher._QUOTE_ENDPOINT + "=" + ",".join(symbols),
                            timeout=(3, 5), allow_redirects=False)
    if response.status_code != 200:
        raise ValueError("Quote service unavailable")
    now = get_market_now("cn")
    return _parse(response.content, symbols, day, now, intraday=True)


def closing_quotes(day, stocks, themes, *, audit=None):
    """Prioritize pool members, then small complete concepts. Stop on the first failed batch."""
    codes = {s["code"] for s in stocks if s.get("price_fen")}
    closed = {s["code"] for s in stocks if s["pool"] == "closed"}
    ordered = dict.fromkeys(sorted(codes))
    for theme in sorted(themes, key=lambda t: (len(t["members"]), t["id"])):
        members = {m["code"] for m in theme["members"]}
        if theme["complete"] and members & closed and len(ordered.keys() | members) <= 800:
            ordered.update(dict.fromkeys(sorted(members)))
    symbols = [_to_tencent_symbol(code) for code in list(ordered)[:800]]
    if audit is None:
        audit = {}
    audit.update(http_requests=0, requested_symbols=len(symbols))
    details = audit.setdefault("rejections", {})
    quotes = {}
    rejected = {s[2:]: "stopped" for s in symbols}
    for i in range(0, len(symbols), 100):
        if i:
            sleep(0.35)
        batch = symbols[i:i + 100]
        rejected.update({s[2:]: "request" for s in batch})
        try:
            audit["http_requests"] += 1
            response = requests.get(TencentFetcher._QUOTE_ENDPOINT + "=" + ",".join(batch),
                                    timeout=(3, 6), allow_redirects=False)
            now = get_market_now("cn")
            if response.status_code != 200 or now.date() != day:
                audit["stop"] = "http" if response.status_code != 200 else "date_changed"
                if response.status_code != 200:
                    audit["http_status"] = response.status_code
                break
            rejected.update({s[2:]: "missing" for s in batch})
            quotes.update(_parse(response.content, batch, day, now, rejected=rejected, details=details))
        except (requests.RequestException, UnicodeError) as exc:
            audit["stop"] = type(exc).__name__
            break
    audit["valid_quotes"] = len(quotes)
    for theme in themes:
        members = {m["code"] for m in theme["members"]}
        if theme["complete"] and members & closed:
            theme["quote_gaps"] = {c: rejected.get(c, "budget") for c in sorted(members - quotes.keys())}
    return quotes
