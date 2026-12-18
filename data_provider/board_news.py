"""Collect dated third-party limit-up labels and separately sourced exchange notices."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re
from urllib.parse import urlencode

import requests


_SHANGHAI = timezone(timedelta(hours=8))
_THS_BASE = "https://data.10jqka.com.cn/dataapi/limit_up/"
THS_POOL_URL = _THS_BASE + "limit_up_pool"
THS_BROKEN_URL = _THS_BASE + "open_limit_pool"
_THS_FIELDS = (
    "code,name,reason_type,first_limit_up_time,last_limit_up_time,open_num,limit_up_suc_rate,"
    "currency_value,limit_up_type,order_amount,is_new,turnover_rate,change_rate,last_price,"
    "limit_up_days,market_id,turnover,latest,high_days"
)
_NOTICES_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
_CODE = re.compile(r"[0-9]{6}")
_HEADERS = {
    "User-Agent": "daily_stock_analysis/1.0 (personal research)",
    "Accept": "application/json",
}


def _get_page(url: str, params: dict) -> tuple[dict, str]:
    """Record response receipt independently of publication and later database writes."""
    try:
        response = requests.get(url, params=params, headers=_HEADERS, timeout=(4, 8))
        observed_at = datetime.now(_SHANGHAI).isoformat(timespec="milliseconds")
        response.raise_for_status()
        payload = response.json()
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "error"
        raise ValueError(f"HTTP {status}") from exc
    except (requests.RequestException, ValueError) as exc:
        raise ValueError(f"request failed ({type(exc).__name__})") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise ValueError("invalid data envelope")
    return payload, observed_at


def _seal_time(value: object, trade_date: date) -> int:
    if not re.fullmatch(r"[0-9]{10}", str(value)):
        raise ValueError("missing or invalid seal timestamp")
    seconds = int(str(value))
    if datetime.fromtimestamp(seconds, _SHANGHAI).date() != trade_date:
        raise ValueError("seal date differs from requested session")
    return seconds


def fetch_ths_rows(trade_date: date, *, broken: bool = False) -> list[dict]:
    """Read a whole THS pool, retaining its native field values for the pool adapter.

    This endpoint does not echo a verified trade date. Validate both timestamps
    on every row. In particular, an empty list cannot establish a dated empty pool.
    """
    endpoint = THS_BROKEN_URL if broken else THS_POOL_URL
    limit = 200
    rows = []
    seen = set()
    expected = None
    for page in range(1, 6):
        params = {
            "page": page, "limit": limit, "date": trade_date.strftime("%Y%m%d"),
            "filter": "HS,GEM2STAR", "order_field": "first_limit_up_time",
            "order_type": 0, "field": _THS_FIELDS,
        }
        payload, observed_at = _get_page(endpoint, params)
        data = payload["data"]
        meta, items = data.get("page"), data.get("info")
        if payload.get("status_code") != 0 or not isinstance(meta, dict) or not isinstance(items, list):
            raise ValueError("invalid THS pool")
        total = meta.get("total")
        if type(total) is not int or total <= 0:
            raise ValueError("THS pool date cannot be established")
        if expected is None:
            expected = total
        if (
            total != expected or meta.get("page") != page or meta.get("limit") != limit
            or meta.get("count") != (total + limit - 1) // limit
            or len(items) != min(limit, total - len(rows))
        ):
            raise ValueError("inconsistent THS page or count")
        source_url = f"{endpoint}?{urlencode(params)}"
        for row in items:
            code = row.get("code") if isinstance(row, dict) else None
            if not isinstance(code, str) or not _CODE.fullmatch(code) or code in seen:
                raise ValueError("invalid or duplicate THS code")
            first = _seal_time(row.get("first_limit_up_time"), trade_date)
            last = _seal_time(row.get("last_limit_up_time"), trade_date)
            if first > last:
                raise ValueError("invalid seal time order")
            seen.add(code)
            rows.append({**row, "observed_at": observed_at, "source_url": source_url})
        if len(rows) == expected:
            return rows
    raise ValueError("THS pool exceeds page budget")


def _notice_items(row: dict, requested: set[str], trade_date: date, observed_at: str) -> list[dict]:
    # The filing date is often tomorrow for this evening's publication. Only
    # the actual Eastmoney display timestamp identifies the observation day.
    display = row.get("display_time")
    if not isinstance(display, str):
        raise ValueError("missing display time")
    stamp = datetime.fromisoformat(re.sub(r":(\d{3})$", r".\1", display))
    if stamp.tzinfo is not None or len(display) < 19:
        raise ValueError("invalid display time")
    if stamp.date() != trade_date:
        return []
    published = stamp.replace(tzinfo=_SHANGHAI)
    if published > datetime.fromisoformat(observed_at):
        raise ValueError("future display time")
    article, title = row.get("art_code"), row.get("title_ch") or row.get("title")
    if not re.fullmatch(r"AN[0-9]+", str(article)) or not isinstance(title, str) or not title.strip():
        raise ValueError("missing notice reference or title")
    if not isinstance(row.get("codes"), list):
        raise ValueError("missing notice symbols")
    codes = {
        entry["stock_code"] for entry in row["codes"]
        if isinstance(entry, dict) and isinstance(entry.get("stock_code"), str)
    }
    if not codes:
        raise ValueError("missing notice symbols")
    return [
        {
            "code": code, "kind": "announcement", "title": title.strip(),
            "summary": "公司公告，时间为东方财富展示时间。与涨停的关联待核实。",
            "published_at": published.isoformat(timespec="milliseconds"),
            "observed_at": observed_at, "source": "东方财富公告",
            "url": f"https://data.eastmoney.com/notices/detail/{code}/{article}.html",
            "themes": [],
        }
        for code in sorted(requested & codes)
    ]


def _notices(trade_date: date, codes: list[str], errors: list[str]) -> list[dict]:
    """Query stock lists in batches. Keep verified announcements if another page fails."""
    found = {}
    rejected = 0
    # At most ten HTTP requests even if the service ignores our stock or date filters.
    budget = 10
    for start in range(0, len(codes), 80):
        batch = codes[start:start + 80]
        requested = set(batch)
        total = None
        page = 1
        while True:
            if not budget:
                errors.append("Eastmoney: announcement page budget exceeded")
                return list(found.values())
            budget -= 1
            params = {
                "sr": -1, "page_size": 100, "page_index": page, "ann_type": "A",
                "client_source": "web", "stock_list": ",".join(batch),
                "begin_time": trade_date.isoformat(), "end_time": (trade_date + timedelta(days=1)).isoformat(),
            }
            try:
                payload, observed_at = _get_page(_NOTICES_URL, params)
            except ValueError as exc:
                errors.append(f"Eastmoney: {exc}")
                return list(found.values())
            data = payload["data"]
            rows, count = data.get("list"), data.get("total_hits")
            if (
                payload.get("success") != 1 or not isinstance(rows, list)
                or type(count) is not int or count < 0 or (total is not None and count != total)
                or data.get("page_index") != page or data.get("page_size") != 100
                or len(rows) != min(100, count - (page - 1) * 100)
            ):
                errors.append("Eastmoney: inconsistent announcement page or count")
                return list(found.values())
            total = count
            for row in rows:
                if not isinstance(row, dict):
                    rejected += 1
                    continue
                try:
                    for item in _notice_items(row, requested, trade_date, observed_at):
                        found.setdefault(item["url"], item)
                except ValueError:
                    rejected += 1
            if page * 100 >= total:
                break
            page += 1
    if rejected:
        errors.append(f"Eastmoney: {rejected} invalid announcements omitted")
    return list(found.values())


def reason_tags(reason: object) -> list[str]:
    if not isinstance(reason, str):
        return []
    tags = (tag.strip() for tag in re.split(r"[+＋]", reason))
    return list(dict.fromkeys(t for t in tags if t not in {"", "-", "--", "未知", "暂无", "暂无数据"}))


def fetch_news(trade_date: date, codes: list[str], *, include_attributions: bool = True) -> dict:
    """Collect only requested codes. With no input codes use the THS pool as a stand-alone source.

    Reason labels are vendor interpretations. The seal time verifies the session,
    not when the interpretation was first published, so published_at stays null.
    """
    if any(not isinstance(code, str) or not _CODE.fullmatch(code) for code in codes):
        raise ValueError("invalid stock code")
    requested = set(codes)
    items, errors = [], []
    gaps = {}
    if include_attributions:
        try:
            rows = fetch_ths_rows(trade_date)
        except ValueError as exc:
            errors.append(f"THS: {exc}")
            gaps = dict.fromkeys(requested, "source_failed")
        else:
            if not requested:
                requested.update(row["code"] for row in rows)
            gaps = dict.fromkeys(requested, "not_listed")
            for row in rows:
                reason = row.get("reason_type")
                if row["code"] not in requested:
                    continue
                tags = reason_tags(reason)
                if not tags:
                    gaps[row["code"]] = "label_missing"
                    continue
                del gaps[row["code"]]
                items.append({
                    "code": row["code"], "kind": "attribution", "title": "同花顺涨停归因",
                    "summary": reason.strip(), "themes": tags,
                    "published_at": None, "observed_at": row["observed_at"],
                    "source": "同花顺", "url": row["source_url"],
                })
    items.extend(_notices(trade_date, sorted(requested), errors))
    return {
        "source": "同花顺、东方财富公告" if include_attributions else "东方财富公告",
        "url": THS_POOL_URL if include_attributions else _NOTICES_URL,
        "trade_date": trade_date.isoformat(), "items": items, "errors": errors, "attribution_gaps": gaps,
    }
