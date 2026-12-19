"""Bounded closing quotes for the selected pools and their complete concepts."""

from datetime import datetime, time
import re
from time import sleep

import requests

from data_provider.board_daily import _units, supports_daily
from data_provider.tencent_fetcher import TencentFetcher, _to_tencent_symbol
from src.core.trading_calendar import get_market_now


def _parse(content, symbols, day, now, *, intraday=False, rejected=None):
    result, seen = {}, set()
    if rejected is None:
        rejected = {}
    for symbol, payload in re.findall(r'v_((?:sh|sz|bj)\d{6})="([^"\r\n]*)";', content.decode("gb18030")):
        code = symbol[2:]
        if symbol not in symbols:
            continue
        if code in seen:
            result.pop(code, None)
            rejected[code] = "duplicate"
            continue
        seen.add(code)
        rejected[code] = "invalid"
        fields = payload.split("~")
        if len(fields) < 62 or fields[2] != code or not re.fullmatch(r"\d{14}", fields[30]):
            continue
        try:
            stamp = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=now.tzinfo)
            close, ref, opening, high, low, upper, lower = [
                _units(fields[i], 100) for i in (3, 4, 5, 33, 34, 47, 48)]
            volume = _units(fields[6], 1)
        except ValueError:
            continue
        if stamp.date() != day or stamp > now:
            rejected[code] = "date"
            continue
        if not volume or (not intraday and stamp.time() < time(15)):
            rejected[code] = "volume" if not volume else "early"
            continue
        if (not all((close, ref, opening, high, low)) or not low <= close <= high
                or not low <= opening <= high or not fields[1].strip()):
            continue
        rejected.pop(code)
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


def closing_quotes(day, stocks, themes):
    """Prioritize pool members, then small complete concepts. Stop on the first failed batch."""
    codes = {s["code"] for s in stocks if s.get("price_fen")}
    closed = {s["code"] for s in stocks if s["pool"] == "closed"}
    ordered = dict.fromkeys(sorted(codes))
    for theme in sorted(themes, key=lambda t: (len(t["members"]), t["id"])):
        members = {m["code"] for m in theme["members"]}
        if theme["complete"] and members & closed and len(ordered.keys() | members) <= 800:
            ordered.update(dict.fromkeys(sorted(members)))
    symbols = [_to_tencent_symbol(code) for code in list(ordered)[:800]]
    quotes = {}
    rejected = {s[2:]: "stopped" for s in symbols}
    for i in range(0, len(symbols), 100):
        if i:
            sleep(0.35)
        batch = symbols[i:i + 100]
        rejected.update({s[2:]: "request" for s in batch})
        try:
            response = requests.get(TencentFetcher._QUOTE_ENDPOINT + "=" + ",".join(batch),
                                    timeout=(3, 6), allow_redirects=False)
            now = get_market_now("cn")
            if response.status_code != 200 or now.date() != day:
                break
            rejected.update({s[2:]: "missing" for s in batch})
            quotes.update(_parse(response.content, batch, day, now, rejected=rejected))
        except (requests.RequestException, UnicodeError):
            break
    for theme in themes:
        members = {m["code"] for m in theme["members"]}
        if theme["complete"] and members & closed:
            theme["quote_gaps"] = {c: rejected.get(c, "budget") for c in sorted(members - quotes.keys())}
    return quotes
