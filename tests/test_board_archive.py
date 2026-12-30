"""Isolated end-to-end tests of snapshots, evidence revisions and local reports."""

from datetime import date, datetime, timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from data_provider import board_news, board_pool, board_themes
from src import board_review
from src.repositories import board_archive as repo
from src.services import board_archive as archive
from src.services.board_report import export
from src.storage import Base, BoardArchiveBar, BoardPracticeAttempt, BoardPracticeOutcome

TODAY = date(2026, 12, 15)
NOW = datetime.fromisoformat("2026-12-15T16:40:00+08:00")


@pytest.fixture
def db(tmp_path):
    db = create_engine(f"sqlite:///{tmp_path / 'archive.sqlite'}")
    Base.metadata.create_all(db, tables=[m.__table__ for m in (
        repo.Run, repo.Stock, repo.Member, repo.Theme, repo.Evidence, repo.Link, BoardArchiveBar,
        BoardPracticeAttempt, BoardPracticeOutcome)])
    try:
        yield SimpleNamespace(session_scope=sessionmaker(bind=db).begin)
    finally:
        db.dispose()


def _response(day, **fields):
    return {"trade_date": str(day), "url": "https://example.org/review", "source": "test", **fields}


def _stock(code, streak=None):
    return {"name": "测试", "code": code, "streak": streak, "break_count": 1, "first_seal": "09:33:00"}


@pytest.fixture
def providers(monkeypatch):
    case = SimpleNamespace(
        now=NOW, title="测试公告", reason="技术进步", display_ms=12,
        closed=[_stock("000001", 2)], broken=[_stock("000002")],
    )

    def themes(day, limit):
        assert day == case.now.date()
        return _response(day, themes=[{
            "id": "id1", "name": "主题", "expected": 2, "complete": True,
            "members": [{"code": "000002", "name": "样本乙"}, {"code": "000001", "name": "样本甲"}],
            "collected_at": case.now.isoformat(),
        }])

    def news(day, codes, **kwargs):
        facts = {"source": "source", "code": "000001", "url": "https://example.org/a",
                 "observed_at": case.now.isoformat(), "themes": []}
        return _response(day, items=[
            dict(facts, kind="attribution", title="归因", summary=case.reason, published_at=None),
            dict(facts, kind="announcement", title=case.title, summary="公告",
                 published_at=f"{day}T15:40:22.{case.display_ms:03d}+08:00"),
        ] if "000001" in codes else [])

    monkeypatch.setattr(archive, "get_market_now", lambda _: case.now)
    monkeypatch.setattr(archive, "trading_sessions", lambda start, end: [start] if start.weekday() < 5 else [])
    monkeypatch.setattr(board_pool, "fetch_pool", lambda day, kind: _response(day, rows=getattr(case, kind)))
    monkeypatch.setattr(board_themes, "fetch_themes", themes)
    monkeypatch.setattr(board_news, "fetch_news", news)
    return case


def test_count_conflicts_and_quote_gaps_are_frozen_by_revision(db, providers, monkeypatch):
    original = board_themes.fetch_themes
    check = dict(id="gn_sample", name="样本", ranked=100, node=99, pages=[80, 20], verified=100, status="conflict")

    def themes(day, limit):
        data = original(day, limit)
        data["themes"][0]["quote_gaps"] = {"000002": "volume"}
        return dict(data, checks=[check], errors=["gn_sample: mismatch"])

    monkeypatch.setattr(board_themes, "fetch_themes", themes)
    first = archive.collect(db, TODAY)
    assert first["quality"] == "partial"
    assert archive.collect(db, TODAY)["action"] == "unchanged"
    check["node"] = 98
    providers.now += timedelta(hours=1)
    second = archive.collect(db, TODAY)
    with db.session_scope() as session:
        old = repo.detail(session, first["id"])
        assert old["themes"][0]["quote_gaps"] == {"000002": "volume"}
        assert old["sources"]["themes"]["checks"][0]["node"] == 99
        assert repo.detail(session, second["id"])["sources"]["themes"]["checks"][0]["node"] == 98


def test_pool_limit_conflict_is_frozen_without_reclassifying_or_losing_rows(db, providers, monkeypatch):
    from copy import deepcopy
    from data_provider import board_snapshot
    from src.services.board_quality import overview

    providers.broken[0].update(price_fen=3080, last_seal=None, break_count=2)
    stock = providers.broken[0]
    original = deepcopy(stock)
    monkeypatch.setattr(archive, "trading_sessions", lambda start, end:
                        [TODAY - timedelta(days=1), TODAY] if start < end else [TODAY])
    quote = dict(name=stock["name"], source="tencent", quote_at="2026-12-15T16:14:30+08:00",
                 close_fen=3080, limit_up_fen=3080)
    monkeypatch.setattr(board_snapshot, "closing_quotes", lambda *a: {stock["code"]: deepcopy(quote)})
    first = archive.collect(db, TODAY)
    assert first["quality"] == "partial" and (first["closed"], first["broken"]) == (1, 1)
    assert archive.collect(db, TODAY)["action"] == "unchanged"
    with db.session_scope() as session:
        run = repo.detail(session, first["id"])
        frozen = next(s for s in run["stocks"] if s["pool"] == "broken")
        assert all(frozen[k] == v for k, v in original.items())
        assert frozen["pool_conflict"]["price_fen"] == frozen["pool_conflict"]["limit_up_fen"] == 3080
        assert all(run["sources"][k]["status"] == "ok" for k in ("closed", "broken"))
        quality = overview(run, {}, [str(TODAY)], [run])
        assert not quality["pools_verified"] and len(quality["pool_conflicts"]) == 1
    quote["limit_up_fen"] = 4000
    providers.now += timedelta(hours=1)
    second = archive.collect(db, TODAY)
    assert second["id"] != first["id"] and second["quality"] == "complete"
    with db.session_scope() as session:
        assert repo.detail(session, first["id"]) == run
        assert not any(s.get("pool_conflict") for s in repo.detail(session, second["id"])["stocks"])
    assert stock == original


def test_repeated_observation_and_amendment_keep_first_seen(db, providers):
    first = archive.collect(db, TODAY)
    providers.now += timedelta(hours=2)
    providers.display_ms = 999
    copy = archive.collect(db, TODAY)
    assert copy["action"] == "unchanged" and copy["id"] == first["id"]
    providers.reason = "修订归因"
    revision = archive.collect(db, TODAY)
    assert revision["id"] != first["id"]
    with db.session_scope() as session:
        old = repo.detail(session, first["id"])
        new = repo.detail(session, revision["id"])
        assert len(repo.history(session)) == 2
        assert session.scalar(select(func.count()).select_from(repo.Evidence)) == 3
    before = {i["kind"]: i for i in old["items"]}
    after = {i["kind"]: i for i in new["items"]}
    assert before["announcement"] == after["announcement"]
    assert before["announcement"]["published_at"].endswith("15:40:22.012000+08:00")
    assert before["attribution"]["summary"] == "技术进步"
    assert before["attribution"]["published_at"] is None
    assert after["attribution"]["first_seen_at"] == providers.now.isoformat()
    assert [m["code"] for m in new["themes"][0]["members"]] == ["000001", "000002"]


def test_attribution_page_change_keeps_first_seen_and_original_link(db, providers, monkeypatch):
    original = board_news.fetch_news
    first = archive.collect(db, TODAY)
    providers.now += timedelta(hours=1)

    def moved(*args, **kwargs):
        result = original(*args, **kwargs)
        result["items"][0]["url"] += "?page=2"
        return result

    monkeypatch.setattr(board_news, "fetch_news", moved)
    assert archive.collect(db, TODAY)["id"] == first["id"]
    providers.title = "新公告"
    second = archive.collect(db, TODAY)
    with db.session_scope() as session:
        assert first["id"] != second["id"]
        attr, = (i for i in repo.detail(session, second["id"])["items"] if i["kind"] == "attribution")
        assert attr["first_seen_at"] == NOW.isoformat() and "?page" not in attr["url"]


def test_backfill_never_loads_todays_theme_members(db, providers, monkeypatch):
    monkeypatch.setattr(board_themes, "fetch_themes", lambda *a, **kw: pytest.fail("future membership"))
    previous = TODAY - timedelta(days=1)
    run = archive.collect(db, previous)
    assert run["is_backfill"] and run["sources"]["themes"]["status"] == "no_historical_membership"
    with db.session_scope() as session:
        view = repo.detail(session, run["id"])
        assert not view["themes"]
        assert all(item["first_seen_at"] == NOW.isoformat() for item in view["items"])


def test_rejected_overlap_does_not_erase_complete_version(db, providers):
    initial = archive.collect(db, TODAY)
    providers.now += timedelta(minutes=15)
    providers.broken = [_stock("000001")]
    partial = archive.collect(db, TODAY)
    assert partial["broken"] is None and partial["sources"]["broken"]["status"] == "conflict"
    with db.session_scope() as session:
        assert repo.preferred(repo.history(session))["id"] == initial["id"]


def test_empty_and_failed_pools_are_distinct(db, providers, monkeypatch):
    providers.closed = []
    providers.broken = []
    run = archive.collect(db, TODAY)
    assert run["closed"] == run["broken"] == 0
    monkeypatch.setattr(board_pool, "fetch_pool", lambda *a: _response("2020-01-01", rows=[]))
    partial = archive.collect(db, TODAY)
    assert partial["closed"] is None and partial["broken"] is None and partial["theme_count"] == 1
    with pytest.raises(RuntimeError):
        archive.collect(db, TODAY - timedelta(days=1))


def test_invalid_time_or_session_never_reaches_sources(db, providers, monkeypatch):
    monkeypatch.setattr(board_pool, "fetch_pool", lambda *a: pytest.fail("unexpected network"))
    providers.now = NOW.replace(hour=15, minute=29)
    for day in (TODAY, TODAY + timedelta(days=1), date(2026, 12, 13)):
        with pytest.raises(ValueError):
            archive.collect(db, day)


def test_one_invalid_input_rolls_back_the_entire_transaction(db, providers):
    with pytest.raises(IntegrityError):
        repo.save(db, TODAY, NOW, {"closed": {"status": "ok"}, "broken": {"status": "ok"}},
                  [dict(_stock("000001"), pool="broken")], [{
                      "id": "x", "name": "board", "members": [{"code": "000001", "name": None}],
                  }], [])
    with db.session_scope() as session:
        assert not repo.history(session)
        assert not session.scalars(select(repo.Stock)).all()


def test_only_unattributed_closed_stocks_are_flagged_and_details_are_versioned(db, providers, monkeypatch, tmp_path):
    providers.closed.append({**_stock("920876", 1), "reason": "暂无数据"})
    original = board_news.fetch_news

    def news(day, codes, **kwargs):
        return {**original(day, codes, **kwargs),
                "attribution_gaps": {"920876": "not_listed", "000002": "not_listed"}}

    monkeypatch.setattr(board_news, "fetch_news", news)
    first = archive.collect(db, TODAY)
    assert first["quality"] == "partial" and first["closed"] == 2 and first["attributed_count"] == 1
    assert board_review._summary(first)["attribution_gaps"] == {"920876": "not_listed"}
    assert archive.collect(db, TODAY)["action"] == "unchanged"
    providers.closed[-1]["reason"] = "示例"
    updated = archive.collect(db, TODAY)
    assert updated["quality"] == "complete" and updated["attributed_count"] == 2
    assert "attribution_gaps" not in updated["sources"]["news"]
    latest = export(db, tmp_path)
    old = tmp_path / f"{TODAY}-{first['id']}.html"
    assert "归因待核实 · 920876" in old.read_text(encoding="utf-8")
    assert "归因待核实 · 920876" not in latest.read_text(encoding="utf-8")


def test_export_escapes_source_text_and_preserves_revisions(db, providers, tmp_path):
    providers.title = "</script><script>alert(1)</script>"
    first = archive.collect(db, TODAY)
    providers.reason = "新归因"
    archive.collect(db, TODAY)
    directory = tmp_path / "export"
    page = export(db, directory)
    assert len(list(directory.glob("*.html"))) == 3
    raw = page.read_text(encoding="utf-8")
    assert providers.title not in raw
    assert f"{TODAY}-{first['id']}.html" in raw
    body = raw.split('id="archive" type="application/json">')[1].split("</script>")[0]
    assert any(i["title"] == providers.title for i in json.loads(body)["items"])


def test_cli_rejects_conflicting_price_flags_before_opening_database(monkeypatch):
    monkeypatch.setattr(board_review.DatabaseManager, "get_instance", lambda: pytest.fail("database opened"))
    with pytest.raises(SystemExit) as exc:
        board_review.main(["--skip-prices", "--fill-prices", "1"])
    assert exc.value.code == 2


def test_cli_closed_day_uses_no_network_and_repeat_export(db, providers, monkeypatch, tmp_path):
    monkeypatch.setattr(board_review.DatabaseManager, "get_instance", lambda: db)
    monkeypatch.setattr(board_review, "get_market_now", lambda _: NOW)
    monkeypatch.setattr(board_review, "trading_sessions", lambda *a: [])
    args = ["--output", str(tmp_path)]
    assert board_review.main(args) == 0
    assert not (tmp_path / "index.html").exists()
    assert board_review.main(args + ["--date", str(TODAY)]) == 0
    monkeypatch.setattr(board_review, "collect", lambda *a, **kw: pytest.fail("external fetch"))
    monkeypatch.setattr(board_review, "fill_prices", lambda *a, **kw: pytest.fail("unexpected price fetch"))
    assert board_review.main(args + ["--export-only"]) == 0
    assert (tmp_path / "index.html").exists()


@pytest.mark.parametrize("flags,stopped,expected", [
    (["--skip-prices"], False, 0), (["--price-source", "sina"], False, 0),
    ([], True, 0), ([], False, 1),
])
def test_cli_limits_practice_quotes_to_automatic_uninterrupted_runs(
        db, providers, monkeypatch, tmp_path, flags, stopped, expected):
    monkeypatch.setattr(board_review.DatabaseManager, "get_instance", lambda: db)
    monkeypatch.setattr(board_review, "fill_prices", lambda *a, **kw: {"failed": int(stopped), "stopped": stopped})
    calls = []

    def followup(database, days):
        calls.append(days)
        return {"requested": 0, "failed": 0}

    monkeypatch.setattr(board_review, "fill_followups", followup)
    assert board_review.main(["--date", str(TODAY), "--output", str(tmp_path), *flags]) == int(stopped)
    assert calls == [[TODAY]] * expected
