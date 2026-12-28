"""Unadjusted mainland A-share bars for date-bounded board-review charts."""

from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from urllib.parse import urlencode

import requests

from data_provider.tencent_fetcher import TencentFetcher, _is_star_market, _to_tencent_symbol
from src.core.trading_calendar import get_market_now


_EM_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
_HEADERS = {
    "User-Agent": "daily_stock_analysis/1.0 (personal research)",
    "Accept": "application/json",
}


class RateLimited(RuntimeError):
    """The calling batch must stop, including any further fallback attempts."""

    def __init__(self, retry_after: str | None = None):
        self.retry_after = retry_after
        super().__init__("Daily history rate limited (HTTP 429)")


def _request(url: str, params: dict, *, array=False) -> dict | list:
    try:
        response = requests.get(url, params=params, headers=_HEADERS, timeout=(4, 8), allow_redirects=False)
        if response.status_code == 429:
            raise RateLimited(response.headers.get("Retry-After"))
        if response.status_code != 200:
            raise ValueError(f"Daily history HTTP {response.status_code}")
        payload = response.json()
    except requests.RequestException as exc:
        raise ValueError(f"Daily history request failed ({type(exc).__name__})") from exc
    if array and isinstance(payload, list):
        return payload
    if array or not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise ValueError("Invalid daily history response")
    return payload


def _units(value, scale: int, *, signed=False, round_yuan=False) -> int | None:
    """Convert prices and volumes exactly. Only the integer-yuan reporting field is rounded."""
    if value in (None, "", "-", "--"):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid daily history number") from exc
    if not amount.is_finite() or amount.copy_abs() > 10**16 or (not signed and amount < 0):
        raise ValueError("Invalid daily history number")
    scaled = amount * scale
    integer = scaled.to_integral_value(rounding=ROUND_HALF_UP)
    if not round_yuan and integer != scaled:
        raise ValueError("Inexact daily history unit")
    return int(integer)


def _bar(fields: list, multiplier: int) -> dict:
    # Both providers order prices as open, close, high, low.
    if not isinstance(fields, list) or len(fields) < 6 or not isinstance(fields[0], str):
        raise ValueError("Incomplete daily history bar")
    session = date.fromisoformat(fields[0])
    if session.isoformat() != fields[0] or session.weekday() >= 5:
        raise ValueError("Invalid daily history date")
    opening, close, high, low = (_units(v, 100) for v in fields[1:5])
    if not all((opening, close, high, low)) or not (low <= opening <= high and low <= close <= high):
        raise ValueError("Invalid daily history OHLC")
    return {
        "date": fields[0], "open_fen": opening, "close_fen": close, "high_fen": high, "low_fen": low,
        "volume_shares": _units(fields[5], multiplier), "amount_yuan": None, "pre_close_fen": None,
    }


def _eastmoney(symbol: str, day: date, count: int) -> tuple[str, list[dict]]:
    market = int(symbol.startswith("sh"))
    params = {
        "secid": f"{market}.{symbol[2:]}", "klt": 101, "fqt": 0, "lmt": count, "end": day.strftime("%Y%m%d"),
        "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
    }
    payload = _request(_EM_URL, params)
    data = payload["data"]
    if (payload.get("rc") != 0 or data.get("market") != market or data.get("code") != symbol[2:]
            or data.get("fqt", 0) not in (0, "0") or not isinstance(data.get("klines"), list)):
        raise ValueError("Unexpected Eastmoney history")
    rows = []
    for line in data["klines"]:
        fields = line.split(",") if isinstance(line, str) else []
        if len(fields) != 11:
            raise ValueError("Unexpected Eastmoney columns")
        # f56 is in lots, including STAR. f57 is yuan. f60 is the signed price change in yuan.
        bar = _bar(fields, 100)
        bar["amount_yuan"] = _units(fields[6], 1, round_yuan=True)
        change = _units(fields[9], 100, signed=True)
        if change is not None and bar["close_fen"] > change:
            bar["pre_close_fen"] = bar["close_fen"] - change
        rows.append(bar)
    return f"{_EM_URL}?{urlencode(params)}", rows


def _supplement_quote(bar: dict, quote: list, symbol: str) -> None:
    # Historical Tencent requests may embed today's quote. Never copy it into an earlier day.
    if not isinstance(quote, list) or len(quote) <= 35 or quote[2] != symbol[2:]:
        return
    try:
        stamp = datetime.strptime(str(quote[30]), "%Y%m%d%H%M%S")
        if stamp.date().isoformat() != bar["date"] or stamp.time() < time(15):
            return
        if _units(quote[3], 100) != bar["close_fen"]:
            return
        reference = _units(quote[4], 100)
        bar["pre_close_fen"] = reference or None
        # Tencent field 35 is price/volume/amount in yuan, unlike field 37 in ten thousands.
        components = str(quote[35]).split("/")
        if len(components) == 3:
            bar["amount_yuan"] = _units(components[2], 1, round_yuan=True)
    except ValueError:
        return  # Optional quote metadata cannot invalidate the verified daily bars.


def _tencent(symbol: str, day: date, count: int) -> tuple[str, list[dict]]:
    params = {"param": f"{symbol},day,,{day.isoformat()},{count},"}
    endpoint = TencentFetcher._KLINE_ENDPOINT
    payload = _request(endpoint, params)
    data = payload["data"].get(symbol)
    if (payload.get("code") != 0 or not isinstance(data, dict) or not isinstance(data.get("day"), list)
            or "qfqday" in data or "hfqday" in data):
        raise ValueError("Unexpected Tencent history")
    # Tencent reports STAR in shares and other A-shares in lots (upstream issue #2350).
    multiplier = 1 if _is_star_market(symbol) else 100
    rows = [_bar(fields, multiplier) for fields in data["day"]]
    if rows and isinstance(data.get("qt"), dict):
        _supplement_quote(rows[-1], data["qt"].get(symbol), symbol)
    return f"{endpoint}?{urlencode(params)}", rows


def _sina(symbol: str, day: date, count: int) -> tuple[str, list[dict]]:
    # This endpoint returns a recent window, without a reliable reference close or a symbol echo.
    # Only the caller with a matching archived closing price may persist it.
    endpoint = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
    size = min(500, count + (get_market_now("cn").date() - day).days + 1)
    params = {"symbol": symbol, "scale": "240", "ma": "no", "datalen": str(size)}
    data = _request(endpoint, params, array=True)
    rows = []
    if len(data) > size:
        raise ValueError("Unexpected Sina history length")
    for rec in data:
        if not isinstance(rec, dict) or rec.get("symbol", symbol) != symbol:
            raise ValueError("Unexpected Sina history")
        row = _bar([rec.get(k) for k in ("day", "open", "close", "high", "low", "volume")], 1)
        if row["date"] <= day.isoformat():
            rows.append(row)
    return f"{endpoint}?{urlencode(params)}", rows[-count:]


def supports_daily(code: str) -> bool:
    return isinstance(code, str) and bool(re.fullmatch(r"(?:(?:00|30|60|68)[0-9]{4}|920[0-9]{3})", code))


def fetch_daily(code: str, day: date, count: int = 30, *, sina_only=False, require_symbol=False) -> dict:
    """Fetch unadjusted bars from one provider, optionally requiring a verified symbol in its response."""
    if sina_only and require_symbol:
        raise ValueError("sina_only and require_symbol are mutually exclusive")
    if not supports_daily(code):
        raise ValueError("Unsupported equity code for board history")
    if type(count) is not int or not 1 <= count <= 250:
        raise ValueError("Expected 1 to 250 bars")
    now = get_market_now("cn")
    if (type(day) is not date or day.weekday() >= 5 or day > now.date()
            or (day == now.date() and now.time() < time(15, 30))):
        raise ValueError("Expected a completed trading day")
    symbol = _to_tencent_symbol(code)
    loaders = [] if sina_only else [("eastmoney", _eastmoney)]
    # The Beijing endpoint returned a live quote but no historical Tencent bars.
    # Do not assume a volume multiplier or substitute a live quote for a dated bar.
    if not sina_only and not symbol.startswith("bj"):
        loaders.append(("tencent", _tencent))
    if not require_symbol:
        loaders.append(("sina", _sina))
    for source, loader in loaders:
        try:
            url, rows = loader(symbol, day, count)
            dates = [row["date"] for row in rows]
            if not 1 <= len(dates) <= count or dates != sorted(set(dates)) or dates[-1] != day.isoformat():
                raise ValueError("Invalid daily history window")
            result = {"source": source, "url": url, "rows": rows}
            # These loaders validate the response's code/market or symbol key. Sina has no such echo.
            if source in ("eastmoney", "tencent"):
                result["code"] = code
            return result
        except ValueError as exc:
            if source == loaders[-1][0]:
                raise ValueError("No verified unadjusted daily history") from exc
