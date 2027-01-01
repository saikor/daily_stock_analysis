"""API acceptance tests for personal closing calls, using an isolated SQLite archive."""

from contextlib import nullcontext
from datetime import date, datetime, time
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.app import create_app
from api.deps import get_db
from src.repositories import board_archive as repo
from src.storage import Base, BoardPracticeAttempt, BoardPracticeOutcome, to_utc_naive_datetime


BASE = "/api/v1/board-practice"
ATTEMPTS = BASE + "/attempts"
HEADERS = {"X-Board-Practice": "1"}
FRIDAY, MONDAY, TUESDAY = [date(2026, 12, d) for d in (11, 14, 15)]
CODE = "000001"
PRICES = {FRIDAY: 1100, MONDAY: 1210, TUESDAY: 1331}


def _at(day, clock="18:00:00"):
    return datetime.combine(day, time.fromisoformat(clock), tzinfo=repo.SHANGHAI)


@pytest.fixture
def practice(tmp_path, monkeypatch):
    path = tmp_path / "practice.sqlite"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setattr("api.middlewares.auth.is_auth_enabled", lambda: False)
    monkeypatch.setattr("requests.Session.request", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    engine = create_engine(f"sqlite:///{path}")
    tables = (repo.Run, repo.Stock, repo.Theme, repo.Member, repo.Evidence, repo.Link, repo.Bar,
              BoardPracticeAttempt, BoardPracticeOutcome)
    Base.metadata.create_all(engine, tables=[m.__table__ for m in tables])
    sessions = sessionmaker(bind=engine)
    db = SimpleNamespace(session_scope=sessions.begin, now=_at(FRIDAY))
    monkeypatch.setattr("src.services.board_practice.get_market_now", lambda market: db.now)

    def isolated_session():
        with sessions() as session:
            yield session

    app = create_app(static_dir=tmp_path)
    app.dependency_overrides[get_db] = isolated_session
    app.router.lifespan_context = lambda _: nullcontext()  # No scheduler or network warm-up.
    try:
        with TestClient(app) as client:
            yield client, db
    finally:
        engine.dispose()


def _archive(db, day=FRIDAY, *, observed=None, pool="closed", items=()):
    observed = observed or _at(day, "16:00")
    sources = {key: {"status": "ok", "source": "test"} for key in ("closed", "broken", "themes", "news")}
    stocks = [{
        "code": CODE, "name": "练习样本", "pool": pool, "industry": "零部件",
        "price_fen": PRICES[day], "streak": {FRIDAY: 1, MONDAY: 2, TUESDAY: 3}[day] if pool == "closed" else None,
        "first_seal": "09:41:00", "last_seal": "10:12:00", "break_count": 1,
        "amount_yuan": 125000000, "seal_yuan": 5500000, "turnover_pct": 5.1,
    }] if pool else []
    themes = [{
        "id": "gn_one", "name": "测试概念", "complete": True, "expected": 1,
        "members": [{"code": CODE, "name": "练习样本"}],
    }]
    return repo.save(db, day, observed, sources, stocks, themes, items)["id"]


def _bar(db, day):
    close = PRICES[day]
    bar = {
        "date": str(day), "open_fen": close - 110, "high_fen": close, "low_fen": close - 120,
        "close_fen": close, "pre_close_fen": close * 10 // 11, "volume_shares": 11200, "amount_yuan": None,
    }
    with db.session_scope() as session:
        session.add(repo.Bar(
            code=CODE, trade_date=day, source="test", detail=json.dumps(bar),
            observed_at=to_utc_naive_datetime(_at(day, "15:45")),
        ))


def test_legacy_pool_conflict_is_frozen_in_new_card_and_cannot_be_selected(practice):
    client, db = practice
    rid = _archive(db)
    with db.session_scope() as session:
        old = repo.detail(session, rid)
    stock = old["stocks"][0]
    stock["closing_quote"] = dict(name=stock["name"], source="tencent", security="GP-A",
                                  quote_at="2026-12-11T15:50:00+08:00", pre_close_fen=1000,
                                  open_fen=1050, low_fen=1000, high_fen=1100, close_fen=1100,
                                  limit_up_fen=1101, limit_down_fen=900)
    rid = repo.save(db, FRIDAY, _at(FRIDAY, "16:10"), old["sources"], old["stocks"],
                    old["themes"], old["items"])["id"]
    card = _sheet(client, rid)["cards"][0]
    assert card["pool_conflict"]["pool"] == "closed" and not card["screen"]["selected"]
    assert any("池价冲突" in r for r in card["screen"]["reasons"])
    body = _decision(client, rid)
    attempt = _post(client, ATTEMPTS, body)
    assert attempt["card"]["pool_conflict"] == card["pool_conflict"]
    assert client.get(f"{ATTEMPTS}/{attempt['id']}").json()["card"] == attempt["card"]


def _sheet(client, run):
    response = client.get(f"{BASE}/sheets/{run}")
    assert response.status_code == 200, response.text
    return response.json()


def _decision(client, run, **changes):
    card = _sheet(client, run)["cards"][0]
    assert card["code"] == CODE
    return {
        "request_id": "abcdefgh12345678", "run_id": run, "code": CODE, "fingerprint": card["fingerprint"],
        "role": "前排", "call": "yes", "reason": "私密判断依据", "watch": "私密观察条件",
        "invalidation": "私密失效条件", **changes,
    }


def _post(client, url, body=None, *, status=200):
    response = client.post(url, json=body or {}, headers=HEADERS)
    assert response.status_code == status, response.text
    return response.json()


def test_cross_year_plan_and_reveal_keep_real_calendar_and_cutoff(practice):
    client, db = practice
    day, target = date(2026, 12, 31), date(2027, 1, 4)
    db.now = _at(day)
    sources = {key: {"status": "ok", "source": "test"} for key in ("closed", "broken", "themes", "news")}
    stocks = [dict(code=CODE, name="跨年样本", pool="closed", price_fen=1100, streak=1)]
    rid = repo.save(db, day, _at(day, "16:00"), sources, stocks, [], [])["id"]
    view = _sheet(client, rid)
    assert (view["next_date"], view["mode"]) == (str(target), "plan")
    attempt = _post(client, ATTEMPTS, _decision(client, rid))
    assert attempt["card"]["next_date"] == str(target)
    db.now = _at(date(2027, 1, 1))
    assert _post(client, f"{ATTEMPTS}/{attempt['id']}/reveal", status=409)["error"] == "not_due"
    db.now = _at(target)
    assert _post(client, f"{ATTEMPTS}/{attempt['id']}/reveal", status=409)["error"] == "missing_target"
    # A later available archive must not stand in for the immediately next session.
    repo.save(db, date(2027, 1, 5), _at(date(2027, 1, 5), "16:00"), sources, stocks, [], [])
    assert _post(client, f"{ATTEMPTS}/{attempt['id']}/reveal", status=409)["error"] == "missing_target"
    assert client.get(f"{ATTEMPTS}/{attempt['id']}").json()["card"] == attempt["card"]


def test_book_is_private_html_without_preloaded_personal_notes(practice):
    client, db = practice
    _post(client, ATTEMPTS, _decision(client, _archive(db)))
    page = client.get(BASE + "/book")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "no-store" in page.headers["cache-control"] and page.headers["x-frame-options"] == "DENY"
    assert "connect-src 'self'" in page.headers["content-security-policy"]
    assert "打板练习本" in page.text and "私密判断依据" not in page.text


@pytest.mark.parametrize("first", ["skip", "yes", "no"])
def test_watch_respects_frozen_first_plan(practice, monkeypatch, first):
    from src.services import board_watch

    client, db = practice
    monkeypatch.setattr(board_watch, "CACHE", board_watch.WatchCache())
    monkeypatch.setattr(board_watch, "get_market_now", lambda _: db.now)
    calls = []
    monkeypatch.setattr(board_watch, "watch_quotes", lambda codes, day: calls.append(codes) or {})
    path = BASE + "/watch"
    assert client.post(path).status_code == 403
    assert client.post(path, headers={**HEADERS, "Origin": "null"}).status_code == 403
    body = _decision(client, _archive(db), call=first)
    original = _post(client, ATTEMPTS, body)
    _post(client, ATTEMPTS, {**body, "request_id": "another-decision", "call": "yes"})
    assert not _post(client, path)["stocks"]
    db.now = _at(MONDAY, "10:00")
    before = client.get(ATTEMPTS).json()
    response = client.get(path)
    assert "no-store" in response.headers["cache-control"]
    assert response.json()["total"] == int(first != "skip") and not calls
    result = _post(client, path)
    if first == "skip":
        assert not result["stocks"] and not calls
    else:
        stock, = result["stocks"]
        assert stock["id"] == original["id"] and stock["call"] == first
        assert stock["watch"] == body["watch"] and stock["invalidation"] == body["invalidation"]
        assert calls == [(CODE,)] and stock["missing"] and result["failed"]
    assert client.get(ATTEMPTS).json() == before
    db.now = _at(TUESDAY, "10:00")
    assert not _post(client, path)["stocks"]


def test_empty_archive_and_unknown_references(practice):
    client, _ = practice
    assert client.get(BASE + "/days").json()["items"] == []
    assert client.get(ATTEMPTS).json()["items"] == []
    assert client.get(BASE + "/mistakes").json() == {"items": []}
    for path in (BASE + "/sheets/42", ATTEMPTS + "/42", ATTEMPTS + "/42/retry"):
        assert client.get(path).status_code == 404
    _post(client, ATTEMPTS + "/42/reveal", status=404)
    _post(client, ATTEMPTS + "/42/review", {"tag": "题材分歧"}, status=404)


def test_session_and_batch_must_both_be_ready_and_backfills_are_always_replays(practice):
    client, db = practice
    run = _archive(db, observed=_at(FRIDAY, "15:25"))
    db.now = _at(FRIDAY, "15:29:59")
    assert client.get(BASE + "/days").json()["items"] == []
    assert client.get(f"{BASE}/sheets/{run}").status_code == 409
    db.now = _at(FRIDAY, "15:30")
    assert _sheet(client, run)["mode"] == "plan"
    weekend = date(2026, 12, 12)
    later = _archive(db, observed=_at(weekend))
    assert client.get(f"{BASE}/sheets/{later}").status_code == 409
    db.now = _at(weekend)
    assert _sheet(client, later)["mode"] == "replay"


def test_save_reload_idempotency_and_conflicts(practice):
    client, db = practice
    run = _archive(db)
    assert [(r["trade_date"], r["run_id"]) for r in client.get(BASE + "/days").json()["items"]] == [
        (str(FRIDAY), run),
    ]
    body = _decision(client, run)
    _post(client, ATTEMPTS, {**body, "fingerprint": "0" * 64}, status=409)
    assert not client.get(ATTEMPTS).json()["items"]
    attempt = _post(client, ATTEMPTS, body)
    assert attempt["mode"] == "plan" and attempt["call"] == "yes" and attempt["code"] == CODE
    assert attempt["outcome"] is None
    assert _post(client, ATTEMPTS, body)["id"] == attempt["id"]
    _post(client, ATTEMPTS, {**body, "call": "no"}, status=409)
    url = f"{ATTEMPTS}/{attempt['id']}"
    assert client.get(url).json()["reason"] == body["reason"]
    assert [r["id"] for r in client.get(ATTEMPTS).json()["items"]] == [attempt["id"]]
    _post(client, url + "/review", {"tag": "题材分歧"}, status=409)
    _bar(db, FRIDAY)
    assert _decision(client, run)["fingerprint"] != body["fingerprint"]
    _post(client, ATTEMPTS, {**body, "request_id": "fresh-key"}, status=409)
    assert _post(client, ATTEMPTS, body) == attempt
    assert client.get(url).json()["card"]["bars"] == []


def test_friday_plan_reveals_only_monday_then_freezes_review_and_redacts_export(practice):
    client, db = practice
    run = _archive(db)
    _bar(db, FRIDAY)
    sheet = _sheet(client, run)
    assert (sheet["trade_date"], sheet["next_date"], sheet["mode"]) == (str(FRIDAY), str(MONDAY), "plan")
    body = _decision(client, run)
    attempt = _post(client, ATTEMPTS, body)
    url = f"{ATTEMPTS}/{attempt['id']}"
    next_run = _archive(db, MONDAY, observed=_at(MONDAY, "15:25"))
    _bar(db, MONDAY)
    db.now = _at(MONDAY, "15:29:59")
    assert _post(client, url + "/reveal", status=409)["error"] == "not_due"
    assert client.get(url).json()["outcome"] is None
    db.now = _at(MONDAY)
    revealed = _post(client, url + "/reveal")["outcome"]
    assert revealed["status"] == "promoted" and revealed["run_id"] == next_run
    assert revealed["tradability"] == "unknown"
    assert (revealed["open_pct"], revealed["high_pct"], revealed["close_pct"]) == pytest.approx((0, 10, 10))
    _archive(db, MONDAY, observed=_at(MONDAY, "19:00"), pool="broken")
    db.now = _at(TUESDAY)
    assert _post(client, url + "/reveal")["outcome"] == revealed
    debrief = {"tag": "题材分歧", "note": "私密复盘备注"}
    _post(client, url + "/review", debrief)
    saved = client.get(url).json()
    assert saved["tag"] == debrief["tag"] and saved["note"] == debrief["note"]
    assert saved["call"] == "yes" and saved["outcome"] == revealed
    download = client.get(BASE + "/export")
    assert "attachment" in download.headers["content-disposition"] and "no-store" in download.headers["cache-control"]
    exported = download.json()
    assert len(exported["items"]) == 1 and exported["summary"] == client.get(ATTEMPTS).json()["summary"]
    assert exported["summary"]["overall"]["correct"] == 1
    assert exported["items"][0]["outcome"]["status"] == "promoted"
    private = {"reason", "note", "watch", "invalidation", "card", "request_id", "created_at", "reviewed_at"}
    assert private.isdisjoint(exported["items"][0])
    assert "revealed_at" not in exported["items"][0]["outcome"]
    serialized = json.dumps(exported, ensure_ascii=False)
    assert "私密" not in serialized and body["request_id"] not in serialized


def test_missing_monday_cannot_be_substituted_with_tuesday_but_may_be_backfilled(practice):
    client, db = practice
    run = _archive(db)
    db.now = _at(TUESDAY)
    _archive(db, TUESDAY)
    attempt = _post(client, ATTEMPTS, _decision(client, run, call="no"))
    assert attempt["mode"] == "replay" and attempt["outcome"] is None
    url = f"{ATTEMPTS}/{attempt['id']}/reveal"
    assert _post(client, url, status=409)["error"] == "missing_target"
    partial = {"closed": {"status": "ok"}, "broken": {"status": "unavailable"}}
    repo.save(db, MONDAY, _at(MONDAY), partial, [], [], [])
    assert _post(client, url, status=409)["error"] == "partial_target"
    monday = _archive(db, MONDAY, observed=_at(TUESDAY, "17:00"), pool="broken")
    outcome = _post(client, url)["outcome"]
    assert outcome["status"] == "broken" and outcome["run_id"] == monday
    assert outcome["open_pct"] is None and outcome["close_pct"] is None


def test_calendar_failure_blocks_both_saving_and_revealing(practice, monkeypatch):
    client, db = practice
    run = _archive(db)
    body = _decision(client, run)
    saved = _post(client, ATTEMPTS, body)
    db.now = _at(MONDAY)
    _archive(db, MONDAY)
    monkeypatch.setattr("src.services.board_practice.get_next_trading_date", lambda market, day: None)
    assert _sheet(client, run)["next_date"] is None
    _post(client, ATTEMPTS, _decision(client, run, request_id="retry-key"), status=409)
    _post(client, f"{ATTEMPTS}/{saved['id']}/reveal", status=409)
    history = client.get(ATTEMPTS).json()["items"]
    assert len(history) == 1 and history[0]["outcome"] is None


def test_replay_excludes_future_evidence_and_bars(practice):
    client, db = practice
    db.now = _at(TUESDAY)
    items = [
        {"code": CODE, "kind": kind, "source": "test", "url": f"https://example.org/{i}", "themes": [title],
         "title": title, "summary": title, "published_at": published.isoformat(), "observed_at": seen.isoformat()}
        for i, (kind, title, published, seen) in enumerate([
            ("attribution", "已知归因", _at(FRIDAY, "12:00"), _at(FRIDAY, "15:45")),
            ("attribution", "周一才发布", _at(MONDAY), _at(FRIDAY, "15:45")),
            ("attribution", "周一才看到", _at(FRIDAY, "12:00"), _at(MONDAY)),
            ("announcement", "周一才公告", _at(MONDAY), _at(MONDAY)),
        ])
    ]
    run = _archive(db, items=items)
    _archive(db, MONDAY)
    for day in (FRIDAY, MONDAY, TUESDAY):
        _bar(db, day)
    sheet = _sheet(client, run)
    assert sheet["mode"] == "replay"
    assert [bar["date"] for bar in sheet["cards"][0]["bars"]] == [str(FRIDAY)]
    assert sheet["cards"][0]["reason"] == "已知归因"
    assert "周一才" not in json.dumps(sheet, ensure_ascii=False)
    saved = _post(client, ATTEMPTS, _decision(client, run))
    assert saved["card"] == sheet["cards"][0] and saved["outcome"] is None


def test_later_reference_and_daily_repair_do_not_enter_practice(practice):
    client, db = practice
    db.now = _at(TUESDAY)
    run = _archive(db)
    _bar(db, FRIDAY)
    with db.session_scope() as session:
        row = session.get(repo.Bar, (CODE, FRIDAY))
        row.detail = json.dumps(dict(json.loads(row.detail), reference_source="eastmoney",
                                     reference_observed_at=_at(MONDAY).isoformat()))
    card = _sheet(client, run)["cards"][0]
    assert card["version"] == "close-v2" and card["bars"][0]["pre_close_fen"] is None
    with db.session_scope() as session:
        session.get(repo.Bar, (CODE, FRIDAY)).observed_at = to_utc_naive_datetime(_at(MONDAY))
    assert _sheet(client, run)["cards"][0]["bars"] == []


def test_plan_cutoff_and_redo_are_separate_attempts(practice):
    client, db = practice
    run = _archive(db)
    db.now = _at(MONDAY, "09:14:59")
    body = _decision(client, run)
    first = _post(client, ATTEMPTS, body)
    assert first["mode"] == "plan"
    db.now = _at(MONDAY, "09:15")
    _post(client, ATTEMPTS, {**body, "request_id": "stale-key"}, status=409)
    redo = _post(client, ATTEMPTS, _decision(client, run, request_id="redo-123", call="no"))
    assert redo["mode"] == "replay" and redo["id"] != first["id"]
    assert client.get(f"{ATTEMPTS}/{first['id']}").json()["call"] == "yes"
    history = client.get(ATTEMPTS).json()
    assert history["items"][0]["previous_id"] == first["id"]
    assert history["summary"]["overall"]["repeats"] == 1
    assert history["summary"]["by_mode"]["plan"]["pending"] == 1
    assert history["summary"]["by_mode"]["replay"]["graded"] == 0


@pytest.mark.parametrize("accept", [False, True])
def test_unlisted_plan_can_wait_for_a_quote_before_freezing(practice, accept):
    client, db = practice
    saved = _post(client, ATTEMPTS, _decision(client, _archive(db)))
    db.now = _at(MONDAY)
    _archive(db, MONDAY, pool=None)
    url = f"{ATTEMPTS}/{saved['id']}/reveal"
    assert _post(client, url, status=409)["error"] == "awaiting_quote"
    if accept:
        assert _post(client, url + "?accept_unknown=true")["outcome"]["status"] == "unknown"
    _bar(db, MONDAY)
    assert _post(client, url)["outcome"]["status"] == ("unknown" if accept else "not_closed")


def test_decision_validation_and_skip(practice):
    client, db = practice
    body = _decision(client, _archive(db))
    for changes in ({"reason": " "}, {"watch": ""}, {"invalidation": ""}, {"call": "maybe"}, {"mode": "plan"}):
        _post(client, ATTEMPTS, {**body, **changes}, status=422)
    for changes in ({"code": "000002"}, {"run_id": 42}):
        _post(client, ATTEMPTS, {**body, **changes}, status=404)
    skip = _post(client, ATTEMPTS, {**body, "call": "skip", "watch": "", "invalidation": ""})
    assert skip["call"] == "skip" and skip["outcome"] is None
    assert client.get(ATTEMPTS).json()["summary"]["overall"]["skip"] == 1


@pytest.mark.parametrize("call,pool,grade,bias", [
    ("no", "closed", "wrong", "missed"),
    ("yes", "broken", "wrong", "overestimated"),
    ("yes", "closed", "correct", None),
    ("no", "broken", "correct", None),
    ("skip", "closed", "skip", None),
    ("yes", None, "unknown", None),
])
def test_first_index_matches_stats_and_blocks_unresolved_retries(practice, call, pool, grade, bias):
    client, db = practice
    body = _decision(client, _archive(db), call=call)
    first = _post(client, ATTEMPTS, body)
    url = f"{ATTEMPTS}/{first['id']}"
    index = BASE + "/mistakes"
    assert client.get(index).json()["items"][0]["grade"] == ("skip" if call == "skip" else "pending")
    assert client.get(url + "/retry").status_code == 409
    assert _post(client, url + "/retry", body, status=409)["error"] == "not_graded"
    db.now = _at(MONDAY)
    revised = _archive(db, observed=_at(FRIDAY, "19:00"))
    later = _post(client, ATTEMPTS, _decision(client, revised, request_id="new-record"))
    assert later["mode"] == "replay"
    _archive(db, MONDAY, pool=pool)
    _post(client, url + "/reveal?accept_unknown=true")
    _post(client, f"{ATTEMPTS}/{later['id']}/reveal")
    response = client.get(index)
    assert "no-store" in response.headers["cache-control"]
    item, = response.json()["items"]
    assert (item["id"], item["mode"], item["repeats"]) == (first["id"], "plan", 1)
    assert (item["grade"], item["bias"]) == (grade, bias)
    assert item["invalidation"] == body["invalidation"] and item["reason"] == body["reason"]
    assert not {"card", "outcome", "watch", "note", "call"}.intersection(item)
    assert client.get(ATTEMPTS).json()["summary"]["overall"][grade] == 1
    assert client.get(f"{ATTEMPTS}/{later['id']}/retry").json()["error"] == "not_first"
    question = client.get(url + "/retry")
    if grade == "unknown":
        assert question.status_code == 409
        assert _post(client, url + "/retry", body, status=409)["error"] == "not_graded"
    elif call == "skip":
        redo = dict(body, request_id="after-skip", call="yes", fingerprint=question.json()["fingerprint"])
        _post(client, url + "/retry", redo)
        counts = client.get(ATTEMPTS).json()["summary"]["overall"]
        assert counts["skip"] == 1 and counts["graded"] == 0 and counts["repeats"] == 2
    else:
        assert question.is_success


def test_blind_retry_freezes_both_versions_and_preserves_personal_review(practice, monkeypatch):
    client, db = practice
    body = _decision(client, _archive(db), call="no")
    url = f"{ATTEMPTS}/{_post(client, ATTEMPTS, body)['id']}"
    db.now = _at(MONDAY)
    locked = _archive(db, MONDAY)
    _post(client, url + "/reveal")
    original = _post(client, url + "/review", {"tag": "角色判错", "note": "私密复盘"})
    _bar(db, FRIDAY)
    _archive(db, MONDAY, observed=_at(MONDAY, "19:00"), pool="broken")
    db.now = _at(TUESDAY)
    monkeypatch.setattr("src.services.board_practice.sheet", lambda *args: pytest.fail("rebuilt sheet"))
    path = url + "/retry"
    response = client.get(path)
    assert "no-store" in response.headers["cache-control"] and "私密" not in response.text
    card = response.json()
    assert card == dict(original["card"], mode="replay", retry_of=original["id"], fingerprint=card["fingerprint"])
    assert not {"outcome", "call", "note", "decision", "tag", "invalidation"}.intersection(card)
    assert card["fingerprint"] != body["fingerprint"]
    redo = dict(body, request_id="new-answer", fingerprint=card["fingerprint"], call="yes", reason="私密重做")
    for change in ({"code": "000002"}, {"run_id": locked}, {"fingerprint": body["fingerprint"]}):
        assert _post(client, path, {**redo, **change}, status=409)["error"] == "stale_card"
    _post(client, path, dict(redo, request_id=body["request_id"]), status=409)
    _post(client, path, dict(redo, retry_of=1), status=422)
    _post(client, path, dict(redo, watch=""), status=422)
    assert len(client.get(ATTEMPTS).json()["items"]) == 1
    saved = _post(client, path, redo)
    assert saved == _post(client, path, redo)
    assert _post(client, path, dict(redo, call="no"), status=409)["error"] == "request_conflict"
    retry = saved["retry"]
    assert retry["mode"] == "replay" and retry["card"] == card and retry["call"] == "yes"
    assert retry["id"] != original["id"] and not retry["note"] and not retry["tag"]
    assert retry["outcome"] == dict(original["outcome"], revealed_at=retry["outcome"]["revealed_at"])
    assert retry["outcome"]["run_id"] == locked and retry["outcome"]["status"] == "promoted"
    assert original == saved["first"] == client.get(url).json()
    summary = client.get(ATTEMPTS).json()["summary"]
    assert summary["overall"]["wrong"] == 1 and summary["overall"]["correct"] == 0
    assert summary["by_mode"]["replay"]["repeats"] == 1
    assert client.get(BASE + "/mistakes").json()["items"][0]["tag"] == "角色判错"
    assert "私密" not in client.get(BASE + "/export").text


def test_retry_rolls_back_when_outcome_cannot_be_saved(practice, monkeypatch):
    from src.services import board_practice as service

    client, db = practice
    body = _decision(client, _archive(db))
    first = _post(client, ATTEMPTS, body)
    db.now = _at(MONDAY)
    _archive(db, MONDAY)
    _post(client, f"{ATTEMPTS}/{first['id']}/reveal")
    before = client.get(ATTEMPTS).json()
    card = client.get(f"{ATTEMPTS}/{first['id']}/retry").json()

    def fail(*args):
        raise service.PracticeError("save_failed", "write failed")

    monkeypatch.setattr(service.book, "save_result", fail)
    redo = dict(body, request_id="rollback-test", fingerprint=card["fingerprint"])
    _post(client, f"{ATTEMPTS}/{first['id']}/retry", redo, status=409)
    assert client.get(ATTEMPTS).json() == before


def test_all_writes_require_explicit_header_and_reject_cross_origin(practice):
    client, db = practice
    body = _decision(client, _archive(db))
    for path, data in ((ATTEMPTS, body), (ATTEMPTS + "/1/reveal", {}), (ATTEMPTS + "/1/review", {"tag": "其他"}),
                       (ATTEMPTS + "/1/retry", body)):
        for headers in ({}, {**HEADERS, "Origin": "http://testserver.example.org"}, {**HEADERS, "Origin": "null"}):
            assert client.post(path, json=data, headers=headers).status_code == 403
    assert not client.get(ATTEMPTS).json()["items"]
    assert client.get(BASE + "/export", headers={"Origin": "http://testserver:1234"}).status_code == 403
    assert client.post(ATTEMPTS, json=body, headers={**HEADERS, "Origin": "http://testserver"}).is_success


def test_book_and_personal_data_require_login_when_enabled(practice, monkeypatch):
    client, _ = practice
    monkeypatch.setattr("api.middlewares.auth.is_auth_enabled", lambda: True)
    for path in ("/book", "/days", "/sheets/1", "/attempts", "/attempts/1", "/export", "/watch",
                 "/mistakes", "/attempts/1/retry"):
        response = client.get(BASE + path)
        assert response.status_code == 401 and response.json()["error"] == "unauthorized"
    assert client.post(BASE + "/watch", headers=HEADERS).status_code == 401
    for path in ("", "/1/reveal", "/1/review", "/1/retry"):
        assert client.post(ATTEMPTS + path, json={}, headers=HEADERS).status_code == 401


def test_loopback_runner_serves_archives_and_notebook_only_on_trusted_hosts(practice, monkeypatch):
    from src.board_practice import create_app as create_local_app

    main, db = practice
    run = _archive(db)
    app = create_local_app()
    app.dependency_overrides[get_db] = main.app.dependency_overrides[get_db]
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        home = client.get("/", follow_redirects=False)
        assert home.is_redirect and home.headers["location"] == BASE + "/book"
        assert client.get(BASE + "/days", headers={"Host": "localhost:8765"}).status_code == 200
        assert client.get(BASE + "/days", headers={"Host": "foreign.example.org"}).status_code == 400
        assert client.get("/api/v1/board-review/runs").json()["items"][0]["id"] == run
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/api/v1/screening/status").status_code == 404
        saved = _post(client, ATTEMPTS, _decision(client, run))
        assert main.get(f"{ATTEMPTS}/{saved['id']}").json() == saved
        monkeypatch.setattr("api.middlewares.auth.is_auth_enabled", lambda: True)
        for path in (BASE + "/book", BASE + "/export", "/api/v1/board-review/runs"):
            assert client.get(path).status_code == 401
