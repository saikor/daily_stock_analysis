"""Read-only board review API against a real, isolated SQLite archive."""

from contextlib import nullcontext
from datetime import date, datetime
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.app import create_app
from api.deps import get_db
from src.repositories import board_archive as repo
from src.storage import Base, BoardArchiveBar


BASE = "/api/v1/board-review"
DAY = date(2026, 12, 15)
PREVIOUS = date(2026, 12, 14)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    path = tmp_path / "test-board.sqlite"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setattr("api.middlewares.auth.is_auth_enabled", lambda: False)
    monkeypatch.setattr(
        "src.services.board_insights.trading_sessions",
        lambda start, end: [d for d in (PREVIOUS, DAY) if start <= d <= end],
    )
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine, tables=[
        model.__table__ for model in (
            repo.Run, repo.Stock, repo.Theme, repo.Member, repo.Evidence, repo.Link, BoardArchiveBar,
        )
    ])
    sessions = sessionmaker(bind=engine)

    def isolated_session():
        with sessions() as session:
            yield session

    # Don't enter the app lifespan: the read-only endpoints need no schedule or external warm-up.
    app = create_app(static_dir=tmp_path)
    app.dependency_overrides[get_db] = isolated_session
    app.router.lifespan_context = lambda _: nullcontext()
    try:
        with TestClient(app) as client:
            yield client, SimpleNamespace(session_scope=sessions.begin)
    finally:
        engine.dispose()


def _save(db, *, day=DAY, incomplete=False):
    name = "部分样本" if incomplete else "完整样本"
    when = datetime.fromisoformat(f"{day}T{18 if incomplete else 16}:00:00+08:00")
    sources = {
        "closed": {"status": "ok", "source": "test"},
        "broken": {"status": "unavailable" if incomplete else "ok", "source": "test"},
        "news": {"status": "ok"}, "themes": {"status": "ok"},
    }
    stocks = [{
        "code": "000001", "name": name, "pool": "closed", "industry": "零部件",
        "price_fen": 960 if day == PREVIOUS else 1056, "streak": 1 if day == PREVIOUS else 2,
        "first_seal": "09:41:00", "last_seal": "10:12:00",
        "break_count": 1, "turnover_pct": 5.1, "amount_yuan": 125000000, "seal_yuan": 5500000,
    }]
    themes = [{
        "id": "gn_one", "name": "模拟题材", "expected": 1, "complete": True, "change_pct": 1.4,
        "members": [{"code": "000001", "name": name}],
    }]
    items = [{
        "code": "000001", "kind": "attribution", "source": "示例榜单", "url": "https://example.org/",
        "title": "模拟归因", "summary": "材料更新", "themes": ["示例材料"], "published_at": None,
    }]
    return repo.save(db, day, when, sources, stocks, themes, items)["id"]


def test_run_history_day_limit_and_frozen_detail(archive):
    client, db = archive
    earlier, complete, latest = _save(db, day=PREVIOUS), _save(db), _save(db, incomplete=True)
    assert client.get(f"{BASE}/runs", params={"day": str(PREVIOUS)}).json()["items"][0]["id"] == earlier
    history = client.get(f"{BASE}/runs", params={"day": str(DAY)}).json()["items"]
    assert [r["id"] for r in history] == [latest, complete]
    assert history[0]["broken"] is None and history[1]["broken"] == 0
    assert history[0]["schema"] == 1 and "stocks" not in history[0]
    assert client.get(f"{BASE}/runs?limit=1").json()["items"] == history[:1]
    detail = client.get(f"{BASE}/runs/{complete}").json()
    assert detail["stocks"][0]["name"] == "完整样本"
    assert detail["themes"][0]["members"] == [{"code": "000001", "name": "完整样本"}]
    assert detail["items"][0]["first_seen_at"] == f"{DAY}T16:00:00+08:00"
    assert "groups" not in detail and "bars" not in detail["stocks"][0]


def test_same_source_history_conflict_is_shared_by_api_dynamic_and_offline_without_writes(archive, tmp_path):
    from sqlalchemy import select
    from src.services import board_report

    client, db = archive
    _save(db, day=PREVIOUS)
    rid = _save(db)
    fields = dict(open_fen=904, high_fen=960, low_fen=899, close_fen=960, volume_shares=11200)
    with db.session_scope() as session:
        for day in (PREVIOUS, DAY):
            detail = dict(fields, date=str(day), pre_close_fen=None, amount_yuan=None)
            if day == DAY:
                detail.update(open_fen=1000, high_fen=1056, low_fen=995, close_fen=1056,
                              comparison_history={str(PREVIOUS): dict(fields, volume_shares=18200)})
            session.add(BoardArchiveBar(code="000001", trade_date=day, source="eastmoney",
                                        detail=json.dumps(detail), observed_at=datetime(day.year, day.month, day.day, 8)))
    with db.session_scope() as session:
        raw_before = list(session.execute(select(BoardArchiveBar.__table__)))
        run_before = repo.detail(session, rid)
    data = client.get(f"{BASE}/runs/{rid}/insights").json()
    quality = data["quality_overview"]
    assert quality["history_conflicts"][0]["fields"]["volume_shares"] == {"original": 11200, "comparison": 18200}
    assert quality["mixed_count"] == quality["matched_count"] == 0
    assert quality["same_conflict_count"] == 1 and quality["streak_sources"][0]["status"] == "conflict"
    assert data["stocks"]["000001"]["price_status"] == "ok"
    dynamic = client.get(f"{BASE}/report?run_id={rid}").text
    board_report.export(db, tmp_path, rebuild=True)
    offline = (tmp_path / f"{DAY}-{rid}.html").read_text(encoding="utf8")
    for html in (dynamic, offline):
        assert 'id="history-conflicts"' in html and "原值 11200 / 同批历史 18200" in html
        assert "0 只跨来源" in html and "1 只同源冲突" in html
    with db.session_scope() as session:
        assert list(session.execute(select(BoardArchiveBar.__table__))) == raw_before
        assert repo.detail(session, rid) == run_before


def test_insights_use_requested_revision_and_preserve_missing_history(archive):
    client, db = archive
    rid = _save(db)
    _save(db, incomplete=True)
    response = client.get(f"{BASE}/runs/{rid}/insights")
    assert response.status_code == 200
    data = response.json()
    quality = data["quality_overview"]
    trend = data["coverage_trend"]
    assert trend["counts"] == {"natural": 1, "backfill": 0, "missing": 1}
    assert trend["days"][-1]["run_id"] == rid
    assert trend["days"][-1]["ready"] == 0 and trend["days"][-1]["windows"] == 1
    assert "coverage_trend" not in quality
    assert quality["theme_matched"] == 1 and quality["theme_total"] == 1
    assert quality["price_missing"] == 1 and quality["references"] == 0
    assert quality["history"][-1]["run_id"] == rid
    assert data["dates"][-1] == str(DAY)
    assert data["run_ids"][-1] == rid
    assert len(data["dates"]) == len(data["run_ids"])
    assert not data["mixed_sources"]
    assert data["stocks"]["000001"]["bars"] == []
    assert data["stocks"]["000001"]["price_status"] == "missing"
    groups = {g["key"]: g for g in data["groups"]}
    for key in ("r示例材料", "mgn_one"):
        group = groups[key]
        assert group["counts"][-1] == 1
        assert len(group["counts"]) == len(data["dates"])
        assert all(value is None for value in group["counts"][:-1])
        assert group["yesterday"] == []


def test_insights_link_prior_session_and_exclude_future_prices(archive):
    client, db = archive
    earlier, today = _save(db, day=PREVIOUS), _save(db)
    with db.session_scope() as session:
        for day in (PREVIOUS, DAY):
            price = 960 if day == PREVIOUS else 1056
            bar = {
                "date": str(day), "open_fen": price - 56, "high_fen": price, "low_fen": price - 61,
                "close_fen": price, "pre_close_fen": None, "volume_shares": 11200, "amount_yuan": None,
            }
            session.add(BoardArchiveBar(
                code="000001", trade_date=day, source="test", detail=json.dumps(bar),
                observed_at=datetime(day.year, day.month, day.day, 7, 59),
            ))
    current = client.get(f"{BASE}/runs/{today}/insights").json()
    assert current["dates"][-2:] == [str(PREVIOUS), str(DAY)]
    assert current["run_ids"][-2:] == [earlier, today]
    reason = next(group for group in current["groups"] if group["key"] == "r示例材料")
    assert reason["counts"][-2:] == [1, 1]
    assert [stock["code"] for stock in reason["yesterday"]] == ["000001"]
    assert reason["yesterday"][0]["outcome"] == "2板"
    previous = client.get(f"{BASE}/runs/{earlier}/insights").json()
    assert previous["dates"][-1] == str(PREVIOUS) and today not in previous["run_ids"]
    stock = previous["stocks"]["000001"]
    assert stock["price_status"] == "ok"
    assert [bar["date"] for bar in stock["bars"]] == [str(PREVIOUS)]
    assert stock["bars"][0]["volume_shares"] == 11200
    assert stock["bars"][0]["amount_yuan"] is None and stock["bars"][0]["pre_close_fen"] is None
    assert stock["bars"][0]["observed_at"]


def test_trend_prefers_natural_history_pins_selected_backfill_and_skips_practice(archive, tmp_path):
    from src.services import board_insights, board_report

    client, db = archive
    natural = _save(db, day=PREVIOUS, incomplete=True)
    observed = datetime.fromisoformat(f"{DAY}T17:00:00+08:00")
    repaired = repo.save(db, PREVIOUS, observed, {
        "closed": {"status": "ok"}, "broken": {"status": "ok"},
        "themes": {"status": "no_historical_membership"},
    }, [], [], [])["id"]
    selected = _save(db)
    _save(db, incomplete=True)
    result = client.get(f"{BASE}/runs/{selected}/insights").json()
    assert result["run_ids"] == [repaired, selected]
    assert [r["run_id"] for r in result["coverage_trend"]["days"]] == [natural, selected]
    pinned = client.get(f"{BASE}/runs/{repaired}/insights").json()["coverage_trend"]
    assert pinned["days"] == [{"trade_date": str(PREVIOUS), "run_id": repaired, "kind": "backfill"}]
    with db.session_scope() as session:
        view = board_insights.build(session, repo.detail(session, selected), practice=True)
        assert "coverage_trend" not in view
    html = client.get(f"{BASE}/report?run_id={selected}").text
    assert 'id="coverage-trend"' in html and f'?run_id={natural}#quality' in html
    board_report.export(db, tmp_path, rebuild=True)
    offline = (tmp_path / f"{DAY}-{selected}.html").read_text(encoding="utf-8")
    assert f'{PREVIOUS}-{natural}.html#quality' in offline


def test_same_session_revision_uses_only_immediately_previous_batch(archive):
    client, db = archive
    _save(db, day=PREVIOUS)
    first = _save(db)
    second = _save(db, incomplete=True)
    with db.session_scope() as session:
        data = repo.detail(session, second)
    item = dict(data["items"][0], summary="仅晚间可见", observed_at=data["observed_at"])
    third = repo.save(db, DAY, datetime.fromisoformat(data["observed_at"]), data["sources"],
                      data["stocks"], data["themes"], [item])["id"]
    assert client.get(f"{BASE}/runs/{first}/insights").json()["revision"] is None
    revision = client.get(f"{BASE}/runs/{third}/insights").json()["revision"]
    assert revision["previous_id"] == second
    assert revision["counts"]["revised"] == 1
    assert "仅晚间可见" not in client.get(f"{BASE}/report?run_id={second}").text
    assert "仅晚间可见" in client.get(f"{BASE}/report?run_id={third}").text


def test_html_prefers_usable_version_and_allows_explicit_version(archive):
    client, db = archive
    complete, latest = _save(db), _save(db, incomplete=True)
    response = client.get(f"{BASE}/report")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert response.text == client.get(f"{BASE}/report?run_id={complete}").text
    assert response.text != client.get(f"{BASE}/report?run_id={latest}").text


def test_role_replay_never_embeds_next_batch_until_explicit_reveal(archive, monkeypatch):
    from src.services import board_replay

    client, db = archive
    monkeypatch.setattr(board_replay, "trading_sessions", lambda start, end: [PREVIOUS, DAY] if end == DAY else [end])
    monkeypatch.setattr(board_replay, "get_market_now",
                        lambda market: datetime.fromisoformat("2026-12-15T22:00:00+08:00"))
    earlier = _save(db, day=PREVIOUS)
    url = f"{BASE}/replay?run_id={earlier}"
    question = client.get(url)
    assert question.status_code == 200 and question.headers["cache-control"] == "no-store"
    assert 'id="answer"' not in question.text and str(DAY) not in question.text
    assert f'replay?run_id={earlier}' in client.get(f"{BASE}/report?run_id={earlier}").text
    target = _save(db)
    _save(db, incomplete=True)
    with monkeypatch.context() as guard:
        guard.setattr(board_replay, "answer", lambda *a: pytest.fail("Hidden page read an answer"))
        assert client.get(url).content == question.content
    reply = client.get(url + "&reveal=true")
    assert f"{DAY} · #{target}" in reply.text
    outcomes = json.loads(reply.text.split('id="answer" type="application/json">')[1].split("</script>")[0])
    assert outcomes["000001"]["status"] == "promoted"
    assert client.get(url).content == question.content


def test_export_refreshes_prior_answer_without_changing_prior_evidence(archive, tmp_path, monkeypatch):
    from src.services import board_replay, board_report

    _, db = archive
    monkeypatch.setattr(board_replay, "get_market_now",
                        lambda market: datetime.fromisoformat("2026-12-15T22:00:00+08:00"))
    earlier = _save(db, day=PREVIOUS)
    board_report.export(db, tmp_path)
    folder = tmp_path / "replay"
    body = (folder / f"{earlier}.html").read_bytes()
    result = folder / f"{earlier}-result.html"
    assert 'id="answer"' not in result.read_text(encoding="utf8")
    target = _save(db)
    board_report.export(db, tmp_path)
    assert (folder / f"{earlier}.html").read_bytes() == body
    assert f"{DAY} · #{target}" in result.read_text(encoding="utf8")
    assert f"replay/{target}.html" in (tmp_path / "index.html").read_text(encoding="utf8")


def test_empty_archive_or_unknown_id_uses_standard_error(archive):
    client, _ = archive
    assert client.get(f"{BASE}/runs").json() == {"items": []}
    for path in ("/runs/42", "/runs/42/insights", "/report", "/report?run_id=42", "/replay?run_id=42"):
        response = client.get(BASE + path)
        assert response.status_code == 404
        assert response.json()["error"] == "board_review_run_not_found"
        assert response.json()["message"]


@pytest.mark.parametrize("path", [
    "/replay", "/replay?run_id=0", "/replay?run_id=1&reveal=maybe",
    "/runs?limit=0", "/runs?limit=251", "/runs?day=2026-02-30", "/runs/0",
    "/runs/9223372036854775808", "/report?run_id=-1", "/runs/0/insights", "/runs/9223372036854775808/insights",
])
def test_invalid_parameters(archive, path):
    assert archive[0].get(BASE + path).status_code == 422


def test_board_review_routes_are_read_only_and_require_login_when_enabled(archive, monkeypatch):
    client, _ = archive
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    insights_path = f"{BASE}/runs/{{run_id}}/insights"
    assert {key for key in paths if key.startswith(BASE)} == {
        f"{BASE}/runs", f"{BASE}/runs/{{run_id}}", insights_path, f"{BASE}/report", f"{BASE}/replay",
    }
    responses = paths[insights_path]["get"]["responses"]
    assert {"401", "404", "422"} <= set(responses)
    assert responses["200"]["content"]["application/json"]["schema"]["$ref"] == (
        "#/components/schemas/BoardReviewInsights"
    )
    properties = spec["components"]["schemas"]["BoardReviewInsights"]["properties"]
    assert properties["groups"]["items"]["$ref"].endswith("/BoardReviewGroup")
    assert properties["stocks"]["additionalProperties"]["$ref"].endswith("/BoardReviewStockInsights")
    with monkeypatch.context() as auth:
        auth.setattr("api.middlewares.auth.is_auth_enabled", lambda: True)
        for path in ("/runs", "/runs/1", "/runs/1/insights", "/report", "/replay?run_id=1&reveal=true"):
            response = client.get(BASE + path)
            assert response.status_code == 401 and response.json()["error"] == "unauthorized"
    for route, methods in paths.items():
        if route.startswith(BASE):
            assert set(methods) == {"get"}
