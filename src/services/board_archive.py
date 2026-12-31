"""Build a point-in-time, source-labelled close archive without invoking analysis or an LLM."""

from datetime import date, datetime, time, timedelta
import logging
import re
from time import monotonic
from urllib.parse import urlsplit

from src.core.trading_calendar import get_market_now
from src.repositories import board_archive as repo
from src.services.market_sentiment import trading_sessions
from src.services.board_outcome import pool_conflict

logger = logging.getLogger(__name__)
CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d")


def _url(value):
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        raise ValueError("Invalid source URL")


def _codes(rows):
    codes = {row["code"] for row in rows}
    if len(codes) != len(rows) or any(not re.fullmatch(r"[0-9]{6}", c) for c in codes):
        raise ValueError("Invalid or duplicate code")
    return codes


def _valid_pool(rows, kind):
    _codes(rows)
    for row in rows:
        streak = row.get("streak")
        if streak is not None and (type(streak) is not int or streak < 1 or kind == "broken"):
            raise ValueError("Invalid streak")
        for key in ("first_seal", "last_seal"):
            if row.get(key) is not None and not CLOCK.fullmatch(row[key]):
                raise ValueError("Invalid seal time")
        if row.get("first_seal") and row.get("last_seal") and row["first_seal"] > row["last_seal"]:
            raise ValueError("Inverted seal times")


def _valid_themes(themes):
    if len({t["id"] for t in themes}) != len(themes):
        raise ValueError("Duplicate theme")
    for theme in themes:
        codes = _codes(theme["members"])
        if not codes or (theme["complete"] and theme.get("expected") not in (None, len(codes))):
            raise ValueError("Theme membership count mismatch")
        theme["members"].sort(key=lambda m: m["code"])


def _valid_news(items, codes, day):
    for item in items:
        _url(item["url"])
        if item["code"] not in codes or item["kind"] not in {"news", "attribution", "announcement"}:
            raise ValueError("Invalid evidence scope")
        for field in ("published_at", "observed_at"):
            if item.get(field):
                stamp = datetime.fromisoformat(item[field])
                if stamp.tzinfo is None:
                    raise ValueError("Missing evidence timezone")
                if field == "published_at" and stamp.astimezone(repo.SHANGHAI).date() != day:
                    raise ValueError("Evidence date mismatch")


def _fetch(sources, day, key, loader, field, validate, *, metrics=None):
    """Do not silently interpret failed suppliers as empty lists or expose request secrets."""
    started = monotonic()
    try:
        result = loader()
        if result["trade_date"] != str(day) or not result["source"]:
            raise ValueError("Supplier day mismatch")
        _url(result["url"])
        rows = result[field]
        if not isinstance(rows, list):
            raise ValueError("Invalid response")
        validate(rows)
        errors = result.get("errors") or []
        partial = bool(errors) or (key == "themes" and (not rows or any(not t["complete"] for t in rows)))
        sources[key] = {
            "status": "partial" if partial else "ok", "source": result["source"], "url": result["url"],
            "observed_at": get_market_now("cn").isoformat(), "count": len(rows),
            "errors": [str(e)[:150] for e in errors[:10]], "total": result.get("total"),
        }
        if key == "news" and result.get("attribution_gaps"):
            sources[key]["attribution_gaps"] = result["attribution_gaps"]
        if key == "themes" and result.get("checks"):
            sources[key]["checks"] = result["checks"]
        return rows
    except Exception as exc:
        # Each independent source is a fault boundary. Only the exception class enters the report.
        if metrics is not None:
            metrics["error"] = type(exc).__name__
        logger.warning("Board archive %s unavailable on %s (%s)", key, day, type(exc).__name__)
        sources[key] = {"status": "unavailable", "error": type(exc).__name__,
                        "observed_at": get_market_now("cn").isoformat()}
        return []
    finally:
        if metrics is not None and key in sources:
            sources[key]["collection_metrics"] = dict(metrics, duration_ms=max(0, round((monotonic() - started) * 1000)))


def _attach_quotes(day, stocks, themes, *, audit=None):
    """Freeze independent closing quotes and a reproducible equal-weight session comparison."""
    from data_provider.board_snapshot import closing_quotes

    if audit is not None:
        audit["http_requests"] = 0
    if not any(s.get("price_fen") for s in stocks):
        if audit is not None:
            audit["skipped"] = "no_prices"
        return
    sessions = trading_sessions(day - timedelta(days=35), day)
    if len(sessions) < 2 or sessions[-1] != day:
        if audit is not None:
            audit["skipped"] = "calendar"
        return
    quotes = closing_quotes(day, stocks, themes, audit=audit) if audit is not None else closing_quotes(day, stocks, themes)
    if not quotes:
        logger.warning("No dated closing quotes available on %s", day)
    for stock in stocks:
        q = quotes.get(stock["code"])
        if q and q["close_fen"] == stock.get("price_fen") and q["name"] == stock["name"]:
            stock["closing_quote"] = q
    for theme in themes:
        codes = [m["code"] for m in theme["members"]]
        if (not theme["complete"] or theme.get("expected") != len(codes)
                or not codes or not all(c in quotes for c in codes)):
            continue
        prices = {c: [quotes[c]["close_fen"], quotes[c]["pre_close_fen"]] for c in codes}
        theme["return_window"] = {
            "start": str(sessions[-2]), "end": str(day), "source": "tencent", "prices": prices,
            "change_pct": sum((last - ref) / ref for last, ref in prices.values()) * 100 / len(codes),
            "quote_at": max(quotes[c]["quote_at"] for c in codes),
        }


def collect(database, day: date, *, theme_limit=20):
    from data_provider.board_pool import fetch_pool
    from data_provider.board_themes import fetch_themes
    from data_provider.board_news import fetch_news, reason_tags

    now = get_market_now("cn")
    if day > now.date() or (day == now.date() and now.time() < time(15, 30)):
        raise ValueError("Wait for the completed trading session")
    if not trading_sessions(day, day):
        raise ValueError("Not a trading day")
    if not 1 <= theme_limit <= 20:
        raise ValueError("Use 1 to 20 concepts")
    sources = {}
    closed = _fetch(sources, day, "closed", lambda: fetch_pool(day, "closed"), "rows",
                    lambda rows: _valid_pool(rows, "closed"))
    broken = _fetch(sources, day, "broken", lambda: fetch_pool(day, "broken"), "rows",
                    lambda rows: _valid_pool(rows, "broken"))
    overlap = _codes(closed) & _codes(broken)
    if overlap:
        sources["broken"].update(status="conflict", overlap=sorted(overlap))
        broken = []
    stocks = [dict(row, pool=kind) for kind, rows in (("closed", closed), ("broken", broken)) for row in rows]
    codes = sorted(_codes(stocks))
    items = []
    if codes:
        has_reason = sources["closed"].get("source") == "ths"
        items = _fetch(sources, day, "news",
                       lambda: fetch_news(day, codes, include_attributions=not has_reason), "items",
                       lambda rows: _valid_news(rows, codes, day))
        attributed = {i["code"] for i in items if i["kind"] == "attribution"}
        for s in stocks:
            tags = reason_tags(s.get("reason"))
            if s["pool"] == "closed" and tags and s["code"] not in attributed:
                origin = sources[s["pool"]]
                items.append({
                    "code": s["code"], "kind": "attribution", "title": "同花顺涨停归因",
                    "summary": s["reason"], "source": "同花顺", "url": s.get("source_url") or origin["url"],
                    "observed_at": s.get("observed_at") or origin["observed_at"], "published_at": None,
                    "themes": tags,
                })
        gaps = sources["news"].pop("attribution_gaps", {})
        missing = _codes(closed) - {i["code"] for i in items if i["kind"] == "attribution"}
        if missing:
            fallback = "label_missing" if has_reason else "unverified"
            sources["news"]["attribution_gaps"] = {code: gaps.get(code, fallback) for code in sorted(missing)}
            if sources["news"]["status"] == "ok":
                sources["news"]["status"] = "partial"
    else:
        sources["news"] = {"status": "skipped" if sources["closed"]["status"] != "ok" else "ok", "count": 0}

    themes, attempt = [], {}
    if day == now.date():
        metrics = {}
        themes = _fetch(sources, day, "themes", lambda: fetch_themes(day, limit=theme_limit, metrics=metrics),
                        "themes", _valid_themes, metrics=metrics)
        attempt["themes"] = sources["themes"]["collection_metrics"].copy()
        if get_market_now("cn").date() == day:
            audit, started = {}, monotonic()
            try:
                _attach_quotes(day, stocks, themes, audit=audit)
            except Exception as exc:
                audit["error"] = type(exc).__name__
                logger.warning("Optional closing snapshot unavailable (%s)", type(exc).__name__)
            finally:
                details = audit.pop("rejections", {})
                sources["themes"]["quote_metrics"] = dict(audit, duration_ms=max(0, round((monotonic() - started) * 1000)))
                attempt["closing_quotes"] = sources["themes"]["quote_metrics"].copy()
                if details:
                    sources["themes"]["quote_rejections"] = details
        if get_market_now("cn").date() != day:
            themes = []
            measured = {k: v for k, v in sources["themes"].items() if k in ("collection_metrics", "quote_metrics")}
            sources["themes"] = {"status": "unavailable", "error": "date_changed", **measured}
    else:
        sources["themes"] = {"status": "no_historical_membership"}
    if not themes and not any(sources[k]["status"] == "ok" for k in ("closed", "broken")):
        raise RuntimeError("No verified closing data to archive")
    observed = get_market_now("cn")
    for stock in stocks:
        conflict = pool_conflict(stock, day, observed.isoformat())
        if conflict:
            stock["pool_conflict"] = conflict
    result = repo.save(database, day, observed, sources, stocks, themes, items)
    if attempt:
        result["collection_attempt"] = dict(observed_at=observed.isoformat(), **attempt)
    return result
