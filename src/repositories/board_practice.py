"""Atomic insertion and lookup of the personal notebook and its one-time reveals."""

from datetime import date, timezone
import json

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert

from src.repositories.board_archive import SHANGHAI
from src.storage import BoardPracticeAttempt as Attempt, BoardPracticeOutcome as Outcome, to_utc_naive_datetime


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _stamp(dt):
    return dt.replace(tzinfo=timezone.utc).astimezone(SHANGHAI).isoformat() if dt else None


def by_key(session, request_id):
    return session.scalar(select(Attempt).where(Attempt.request_id == request_id))


def first_attempts(session):
    """Group before filtering, including a skip, even across modes and archive revisions."""
    groups = select(
        func.min(Attempt.id).label("first_id"), func.count().label("attempts"),
    ).group_by(Attempt.trade_date, Attempt.code).subquery()
    query = (select(Attempt, Outcome, groups.c.attempts)
             .join(groups, groups.c.first_id == Attempt.id)
             .outerjoin(Outcome, Outcome.attempt_id == Attempt.id)
             .order_by(Attempt.trade_date.desc(), Attempt.id.desc()))
    # Bound the number of full frozen cards held by the ORM while building the small index.
    for row, result, attempts in session.execute(query.execution_options(yield_per=64)):
        item = describe(row, result)
        item["repeats"] = attempts - 1
        yield item


def is_first(session, row):
    return not session.scalar(select(Attempt.id).where(
        Attempt.trade_date == row.trade_date, Attempt.code == row.code, Attempt.id < row.id,
    ).limit(1))


def save(session, decision, card, now):
    session.execute(insert(Attempt).values(
        request_id=decision["request_id"], run_id=card["run_id"], trade_date=date.fromisoformat(card["trade_date"]),
        next_date=date.fromisoformat(card["next_date"]), code=card["code"], mode=card["mode"],
        created_at=to_utc_naive_datetime(now), decision=encode(decision), snapshot=encode(card),
    ).on_conflict_do_nothing(index_elements=["request_id"]))
    return by_key(session, decision["request_id"])


def save_result(session, attempt_id, run_id, result, now):
    session.execute(insert(Outcome).values(
        attempt_id=attempt_id, run_id=run_id, result=encode(result), revealed_at=to_utc_naive_datetime(now),
    ).on_conflict_do_nothing(index_elements=["attempt_id"]))


def describe(row, result, *, full=True, anonymous=False):
    card, decision = json.loads(row.snapshot), json.loads(row.decision)
    screen = card["screen"]
    fields = {
        "id": row.id, "code": row.code, "name": card["name"], "trade_date": str(row.trade_date),
        "next_date": str(row.next_date), "mode": row.mode, "streak": card["streak"],
        "run_id": row.run_id, "version": card["version"], "theme": screen["theme"],
        "role": decision["role"], "call": decision["call"], "acceleration": screen["acceleration"],
        "market": screen["market"], "selected": screen["selected"], "system_role": screen["role"],
        "tag": row.tag, "outcome": None,
    }
    if result:
        fields["outcome"] = {**json.loads(result.result), "run_id": result.run_id}
        if not anonymous:
            fields["outcome"]["revealed_at"] = _stamp(result.revealed_at)
    if not anonymous:
        fields.update(created_at=_stamp(row.created_at), reviewed_at=_stamp(row.reviewed_at))
        if full:
            fields.update(card=card, note=row.note, reason=decision["reason"], watch=decision["watch"],
                          invalidation=decision["invalidation"])
    return fields


def history(session, *, anonymous=False):
    records = session.execute(select(Attempt, Outcome).outerjoin(Outcome).order_by(Attempt.id.desc()))
    items = [describe(row, result, full=False, anonymous=anonymous) for row, result in records]
    latest = {}
    for item in reversed(items):
        key = item["trade_date"], item["code"]
        item["previous_id"] = latest.get(key)
        latest[key] = item["id"]
    return items
