"""Immutable A-share closing observations in the application's SQLite database."""

from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from src.storage import (
    BoardArchiveBar as Bar,
    BoardArchiveEvidence as Evidence, BoardArchiveLink as Link, BoardArchiveMember as Member,
    BoardArchiveRun as Run, BoardArchiveStock as Stock, BoardArchiveTheme as Theme,
    to_utc_naive_datetime,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(data):
    return sha256(_json(data).encode("utf-8")).hexdigest()


def _instant(timestamp):
    value = datetime.fromisoformat(timestamp)
    if value.tzinfo is None:
        raise ValueError("Archive timestamps must include a timezone")
    return to_utc_naive_datetime(value)


def _local(value):
    return value.replace(tzinfo=timezone.utc).astimezone(SHANGHAI).isoformat() if value else None


def _content(value):
    """Collection timestamps and durations are not revisions of the market data."""
    if isinstance(value, dict):
        return {k: _content(v) for k, v in value.items()
                if k not in {"collected_at", "observed_at", "fetched_at", "duration_ms", "first_seen_at",
                             "collection_metrics", "quote_metrics"}}
    if isinstance(value, list):
        return [_content(v) for v in value]
    return value


def _header(row):
    return {"id": row.id, "trade_date": str(row.trade_date), "observed_at": _local(row.observed_at),
            **json.loads(row.summary)}


def _identity(day, detail):
    # The syndicated display time can be revised by milliseconds on later reads.
    # Preserve the original time of identical articles, but keep content corrections distinct.
    if detail["kind"] == "announcement":
        detail = {k: v for k, v in detail.items() if k != "published_at"}
    elif detail["kind"] == "attribution":
        # A stock can move between list pages. Retain the earliest source link for identical content.
        detail = {k: v for k, v in detail.items() if k != "url"}
    return _hash([str(day) if detail["kind"] == "attribution" else None, detail])


def save(database, day: date, observed_at: datetime, sources, stocks, themes, items):
    """Commit all tables or none. A repeated acquisition never changes first_seen_at."""
    stocks = sorted(stocks, key=lambda r: r["code"])
    themes = sorted(themes, key=lambda r: r["id"])
    evidence = {}
    with database.session_scope() as session:
        existing = {}
        query = (select(Evidence).join(Link).join(Run, Run.id == Link.run_id)
                 .where(Run.trade_date == day, Evidence.kind.in_(("announcement", "attribution")))
                 .order_by(Evidence.first_seen_at, Evidence.fingerprint))
        for e in session.scalars(query):
            existing.setdefault(_identity(day, json.loads(e.detail)), e.fingerprint)
    for item in items:
        # Keep quote-day attributions distinct even if tomorrow's description is identical.
        detail = _content(item)
        canonical = _identity(day, detail)
        key = existing.get(canonical, canonical)
        seen = _instant(item["observed_at"]) if item.get("observed_at") else to_utc_naive_datetime(observed_at)
        if key not in evidence or seen < evidence[key][0]:
            evidence[key] = (seen, detail)
    counts = Counter(r["pool"] for r in stocks)
    # Semantic warnings reduce quality while preserving the supplier's original rows and totals.
    pools = {k: counts[k] if sources[k]["status"] == "ok" else None for k in ("closed", "broken")}
    reasons = {i["code"] for i in items if i["kind"] == "attribution"}
    summary = {
        "schema": 1, "sources": sources, **pools,
        "is_backfill": day != observed_at.astimezone(SHANGHAI).date(),
        "theme_count": len(themes), "member_count": sum(len(t["members"]) for t in themes),
        "evidence_count": len(evidence),
        "attributed_count": sum(s["pool"] == "closed" and s["code"] in reasons for s in stocks),
        "quality": "complete" if (all(v["status"] == "ok" for v in sources.values())
                                  and not any(s.get("pool_conflict") for s in stocks)) else "partial",
    }
    digest = _hash([_content(summary), _content(stocks), _content(themes), sorted(evidence)])
    with database.session_scope() as session:
        result = session.execute(insert(Run).values(
            trade_date=day, observed_at=to_utc_naive_datetime(observed_at),
            digest=digest, summary=_json(summary),
        ).on_conflict_do_nothing(index_elements=["trade_date", "digest"]))
        row = session.scalar(select(Run).where(Run.trade_date == day, Run.digest == digest))
        if result.rowcount == 0:
            return {**_header(row), "action": "unchanged"}
        rid = row.id
        for s in stocks:
            fields = {k: s.get(k) for k in ("code", "pool", "streak", "first_seal", "last_seal", "break_count")}
            session.add(Stock(run_id=rid, **fields, detail=_json({k: v for k, v in s.items() if k not in fields})))
        members = []
        for t in themes:
            session.add(Theme(run_id=rid, theme_id=t["id"], name=t["name"],
                              detail=_json({k: v for k, v in t.items() if k not in {"id", "name", "members"}})))
            members.extend({"run_id": rid, "theme_id": t["id"], "code": m["code"], "name": m["name"]}
                           for m in t["members"])
        if members:
            session.execute(insert(Member), members)
        for key, (seen, detail) in evidence.items():
            published = _instant(detail["published_at"]) if detail.get("published_at") else None
            session.execute(insert(Evidence).values(
                fingerprint=key, code=detail["code"], kind=detail["kind"], published_at=published,
                first_seen_at=seen, detail=_json(detail),
            ).on_conflict_do_nothing(index_elements=["fingerprint"]))
            session.add(Link(run_id=rid, fingerprint=key))
        return {**_header(row), "action": "inserted"}


def history(session, *, limit=100, day=None):
    query = select(Run)
    if day:
        query = query.where(Run.trade_date == day)
    rows = session.scalars(query.order_by(Run.trade_date.desc(), Run.observed_at.desc(), Run.id.desc()).limit(limit))
    return [_header(row) for row in rows]


def preferred(versions):
    """Prefer the latest day and usable sources. A failed refresh cannot hide a good batch."""
    return max(versions, key=lambda v: (
        v["trade_date"], v["closed"] is not None, v["broken"] is not None,
        v["quality"] == "complete", bool(v["theme_count"]), bool(v["attributed_count"]),
        v["observed_at"], v["id"],
    ), default=None)


def daily_bars(session, codes: list[str], days: list[date]) -> dict[str, list[dict]]:
    """Read archived quotes for the selected securities and trading sessions only."""
    quotes = defaultdict(list)
    query = select(Bar).where(Bar.code.in_(codes), Bar.trade_date.in_(days))
    for bar in session.scalars(query):
        quotes[bar.code].append({
            **json.loads(bar.detail), "source": bar.source, "observed_at": _local(bar.observed_at),
        })
    return dict(quotes)


def detail(session, run_id: int):
    row = session.get(Run, run_id)
    if row is None:
        return None
    themes = {t.theme_id: {"id": t.theme_id, "name": t.name, "members": [], **json.loads(t.detail)}
              for t in session.scalars(select(Theme).where(Theme.run_id == run_id))}
    for m in session.scalars(select(Member).where(Member.run_id == run_id).order_by(Member.code)):
        themes[m.theme_id]["members"].append({"code": m.code, "name": m.name})
    stocks = [
        {"code": s.code, "pool": s.pool, "streak": s.streak, "first_seal": s.first_seal,
         "last_seal": s.last_seal, "break_count": s.break_count, **json.loads(s.detail)}
        for s in session.scalars(select(Stock).where(Stock.run_id == run_id).order_by(Stock.code))
    ]
    items = [{**json.loads(e.detail), "published_at": _local(e.published_at), "first_seen_at": _local(e.first_seen_at)}
             for e in session.scalars(select(Evidence).join(Link).where(Link.run_id == run_id)
                                      .order_by(Evidence.first_seen_at, Evidence.fingerprint))]
    return {**_header(row), "themes": list(themes.values()), "stocks": stocks, "items": items}
