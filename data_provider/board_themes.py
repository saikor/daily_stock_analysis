"""Capture the current Sina concept leaderboard and its observed constituents.

Sina's current member lists have no historical effective date. The response
time is an observation boundary, not proof that membership held all day.
Dated Tencent closes only corroborate each selected board's leader.
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import date, datetime, time as wall_time, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime

import requests

from src.core.trading_calendar import get_market_now

from .board_rankings import is_broad_hotspot_board


_RANK_URL = "https://vip.stock.finance.sina.com.cn/q/view/newFLJK.php?param=class"
_MEMBERS_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
_COUNT_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeStockCount"
_QUOTES_URL = "https://qt.gtimg.cn/q="
_PAGE_SIZE = 80
_MAX_PAGES = 8
_CLOSE = wall_time(15)
# Non-topical baskets specific to Sina, in addition to the shared filter.
_BASKETS = {
    "本月解禁", "科创50", "ST板块", "准ST股", "含H股", "含B股", "含GDR", "三板精选", "央企50", "超大盘",
    "保险重仓", "社保重仓",
}


class ThemeUnavailable(ValueError):
    """Current concept data cannot be safely assigned to the requested date."""


def _check_day(day: date) -> datetime:
    now = get_market_now("cn")
    if now.date() != day or now.time() < _CLOSE:
        raise ThemeUnavailable("Concept membership is only observed after today's close in Shanghai")
    return now


def _read(session, url: str, day: date, *, metrics=None, **params) -> requests.Response:
    try:
        if metrics is not None:
            metrics["http_requests"] = metrics.get("http_requests", 0) + 1
        response = session.get(url, params=params, timeout=(4, 8))
        response.raise_for_status()
    except requests.RequestException as exc:
        raise ThemeUnavailable(f"Request failed ({type(exc).__name__})") from exc
    now = _check_day(day)
    try:
        stamp = parsedate_to_datetime(response.headers.get("Date", ""))
    except (ValueError, TypeError, OverflowError) as exc:
        raise ThemeUnavailable("Missing HTTP observation date") from exc
    if stamp.tzinfo is None:
        raise ThemeUnavailable("HTTP observation time lacks timezone")
    local = stamp.astimezone(now.tzinfo)
    if local.date() != day or local.time() < _CLOSE or local > now + timedelta(minutes=2):
        raise ThemeUnavailable("Unexpected HTTP observation date")
    return response


def _rankings(raw: bytes, errors: list[str]) -> tuple[int, list[dict]]:
    body = raw.decode("gb18030").strip().rstrip(";")
    prefix, _, data = body.partition("=")
    if prefix.strip() != "var S_Finance_bankuai_class":
        raise ThemeUnavailable("Unexpected Sina concept payload")
    entries = json.loads(data)
    if not isinstance(entries, dict) or not entries:
        raise ThemeUnavailable("Sina concept list missing")
    ranked = []
    for key, line in entries.items():
        fields = line.split(",") if isinstance(line, str) else []
        if (len(fields) != 13 or fields[0] != key or not re.fullmatch(r"gn_[A-Za-z0-9_]+", key)
                or not fields[1].strip()):
            errors.append("Invalid Sina concept row")
            continue
        name = fields[1].strip()
        if is_broad_hotspot_board(name) or name in _BASKETS:
            continue
        try:
            count, change = int(fields[2]), float(fields[5])
            price, delta = Decimal(fields[10]), Decimal(fields[11])
        except (ValueError, InvalidOperation):
            errors.append(f"{key}: invalid concept metrics")
            continue
        if (count <= 0 or not math.isfinite(change) or not price.is_finite() or price <= 0
                or not delta.is_finite() or not re.fullmatch(r"(?:sh|sz|bj)[0-9]{6}", fields[8])):
            errors.append(f"{key}: invalid leader or metrics")
            continue
        ranked.append({
            "id": key, "name": name, "change_pct": change, "expected": count,
            "leader": fields[8], "price": price, "delta": delta,
        })
    return len(entries), sorted(ranked, key=lambda row: (-row["change_pct"], row["id"]))


def _leader_quotes(session, ranked: list[dict], day: date, metrics=None) -> dict:
    """One batch of dated quotes. Reject stale, pre-close and malformed records."""
    symbols = dict.fromkeys(row["leader"] for row in ranked)
    response = _read(session, _QUOTES_URL + ",".join(symbols), day, metrics=metrics)
    now = _check_day(day)
    verified = {}
    for symbol, payload in re.findall(r'v_((?:sh|sz|bj)[0-9]{6})="([^"\r\n]*)";', response.content.decode("gb18030")):
        fields = payload.split("~")
        if (symbol not in symbols or len(fields) < 32 or fields[2] != symbol[2:]
                or not re.fullmatch(r"[0-9]{14}", fields[30])):
            continue
        try:
            stamp = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=now.tzinfo)
            price, delta = Decimal(fields[3]), Decimal(fields[31])
        except (ValueError, InvalidOperation):
            continue
        if (stamp.date() == day and stamp.time() >= _CLOSE and stamp <= now + timedelta(minutes=2)
                and price.is_finite() and delta.is_finite()):
            verified[symbol] = (price, delta, stamp.isoformat())
    return verified


def _members(session, board, day, errors, deadline, audit, metrics=None):
    key, expected = board["id"], board["expected"]
    members = {}
    pages = (expected + _PAGE_SIZE - 1) // _PAGE_SIZE
    if pages > _MAX_PAGES:
        errors.append(f"{key}: membership exceeds collection budget")
    for page in range(1, min(pages, _MAX_PAGES) + 1):
        if time.monotonic() >= deadline:
            errors.append(f"{key}: collection time budget exhausted")
            break
        time.sleep(0.25)
        try:
            rows = _read(
                session, _MEMBERS_URL, day, metrics=metrics, page=page, num=_PAGE_SIZE, sort="symbol", asc=1, node=key,
            ).json()
        except (ThemeUnavailable, requests.exceptions.JSONDecodeError) as exc:
            errors.append(f"{key} page {page}: {exc}")
            break
        audit["pages"].append(len(rows) if isinstance(rows, list) else None)
        if not isinstance(rows, list) or len(rows) != min(_PAGE_SIZE, expected - len(members)):
            errors.append(f"{key} page {page}: inconsistent member count")
            break
        for row in rows:
            symbol = row.get("symbol") if isinstance(row, dict) else None
            if (not isinstance(symbol, str) or not re.fullmatch(r"(?:sh|sz|bj)[0-9]{6}", symbol)
                    or row.get("code") != symbol[2:] or not isinstance(row.get("name"), str)
                    or not row["name"].strip() or symbol[2:] in members):
                errors.append(f"{key} page {page}: invalid or duplicate member")
                return list(members.values()), False
            if symbol == board["leader"]:
                try:
                    consistent = (Decimal(str(row.get("trade"))) == board["price"]
                                  and Decimal(str(row.get("pricechange"))) == board["delta"])
                except InvalidOperation:
                    consistent = False
                if not consistent:
                    raise ThemeUnavailable(f"{key}: member leader prices disagree")
            members[symbol[2:]] = {"code": symbol[2:], "name": row["name"].strip()}
    complete = len(members) == expected
    if complete and board["leader"][2:] not in members:
        raise ThemeUnavailable(f"{key}: leader missing from member list")
    return list(members.values()), complete


def fetch_themes(trade_date: date, limit: int = 10, *, metrics=None) -> dict:
    """Fetch up to 20 specific concepts, ranked by provider-reported change.

    'complete' means all expected rows were collected exactly once. It does
    not establish a historical effective date for the member list.
    """
    if metrics is not None:
        metrics["http_requests"] = 0
    _check_day(trade_date)
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("Concept limit must be between 1 and 20")
    errors, themes, checks = [], [], []
    conflict_budget = 2
    deadline = time.monotonic() + 60
    with requests.Session() as session:
        total, ranked = _rankings(_read(session, _RANK_URL, trade_date, metrics=metrics).content, errors)
        ranked = ranked[:limit]
        if not ranked:
            raise ThemeUnavailable("No usable Sina concepts")
        quotes = _leader_quotes(session, ranked, trade_date, metrics)
        for board in ranked:
            key = board["id"]
            quote = quotes.get(board["leader"])
            if not quote or quote[:2] != (board["price"], board["delta"]):
                errors.append(f"{key}: leader close or trade date unverified")
                continue
            if time.monotonic() >= deadline:
                errors.append("Concept collection time budget exhausted")
                break
            audit = dict(id=key, name=board["name"], ranked=board["expected"], node=None,
                         pages=[], verified=0, status="incomplete")
            checks.append(audit)
            try:
                # The ranking can cap its count at 100 while membership continues on later pages.
                if board["expected"] >= 100:
                    count = _read(session, _COUNT_URL, trade_date, metrics=metrics, node=key).text.strip().strip('"')
                    if not re.fullmatch(r"[1-9][0-9]{0,4}", count):
                        audit["status"] = "invalid_count"
                        raise ThemeUnavailable(f"{key}: invalid separate member count")
                    audit["node"] = int(count)
                    if int(count) < board["expected"]:
                        # Diagnose at most one two-page conflict. Never admit disputed members.
                        audit["status"] = "conflict"
                        errors.append(f"{key}: rank {board['expected']} exceeds node {count}")
                        pages = (board["expected"] + _PAGE_SIZE - 1) // _PAGE_SIZE
                        if pages <= conflict_budget:
                            conflict_budget -= pages
                            sample, _ = _members(session, board, trade_date, errors, deadline, audit, metrics)
                            audit["verified"] = len(sample)
                        continue
                    board["expected"] = int(count)
                members, complete = _members(session, board, trade_date, errors, deadline, audit, metrics)
                audit.update(verified=len(members), status="ok" if complete else "incomplete")
            except ThemeUnavailable as exc:
                errors.append(str(exc))
                continue
            if members:
                themes.append({
                    "id": key, "name": board["name"], "change_pct": board["change_pct"],
                    "members": members, "expected": board["expected"], "complete": complete,
                    "time_basis": "observed_only", "collected_at": _check_day(trade_date).isoformat(timespec="seconds"),
                    "leader_quote_at": quote[2],
                })
    _check_day(trade_date)
    return {
        "source": "sina_concept", "url": _RANK_URL, "trade_date": trade_date.isoformat(),
        "total": total, "themes": themes, "errors": errors, "checks": checks,
    }
