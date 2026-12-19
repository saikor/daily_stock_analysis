"""Offline S1.1 checks. Use temporary SQLite files and simulated systemd/journal."""
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release
import status as s

NOW = datetime(2024, 1, 9, 22, 40, tzinfo=s.SHANGHAI)
BAD_COUNT = "gn_demo: invalid separate member count"


def create_db(path, *, partial=False):
    sources = {k: {"status": "ok"} for k in ("closed", "broken", "news", "themes")}
    if partial:
        sources["themes"] = {"status": "partial", "errors": [BAD_COUNT, "private note?key=SHOULD_BE_HIDDEN"]}
    raw = json.dumps(dict(quality="partial" if partial else "complete", sources=sources))
    with closing(sqlite3.connect(path)) as db:
        db.execute("create table board_archive_runs(id integer primary key,trade_date text,summary text)")
        db.execute("create table board_practice_attempts(run_id integer references board_archive_runs(id))")
        for name in "abcdefg":
            db.execute(f"create table board_{name}(value int)")
        for i, date in [(19, "2024-01-08"), (20, "2024-01-07")]:
            db.execute("insert into board_archive_runs values(?,?,?)", (i, date, raw))
        db.commit()


@pytest.fixture
def lab(tmp_path, monkeypatch):
    (tmp_path / "backups").mkdir()
    (tmp_path / "data").mkdir()
    db = tmp_path / "data/stock_analysis.db"
    copy = tmp_path / "backups/auto-20240109-223000.sqlite3"
    create_db(db)
    create_db(copy)
    monkeypatch.setattr(release, "DATA", tmp_path)
    monkeypatch.setattr(release, "check_page", lambda route: "ok")
    monkeypatch.setattr(release, "active_dir", lambda: tmp_path)
    monkeypatch.setattr(s, "history", lambda db: None)
    monkeypatch.setattr(s, "resources", lambda unit: {})
    monkeypatch.setattr(s, "show", lambda u, keys: dict(
        ActiveState="active" if u in release.UNITS else "inactive", Result="success",
        NextElapseUSecRealtime="Wed 2024-01-10 22:30:00 CST"))
    return db, copy


def test_healthy_and_pair(lab):
    data = s.collect(release, NOW)
    assert data["status"] == "ok" and data["backup"]["changed_tables"] == []
    assert data["db"]["latest"] == ("2024-01-08", 19)
    assert data["archive"]["id"] == 19 and data["backup"]["attempts"] == 0
    assert "tables" not in data["db"]


@pytest.mark.parametrize("minute,expected", [(29, "current"), (30, "pending"), (34, "pending"), (35, "stale")])
def test_due(lab, minute, expected):
    _, copy = lab
    copy.rename(copy.with_name("auto-20240108-223000.sqlite3"))
    data = s.collect(release, NOW.replace(minute=minute))
    assert data["backup"]["status"] == expected
    assert bool(data["errors"]) == (expected == "stale")


@pytest.mark.parametrize("case", ["missing", "corrupt", "foreign_key", "future", "schema"])
def test_bad_backup(lab, case):
    _, copy = lab
    if case == "missing":
        copy.unlink()
    elif case == "future":
        copy.rename(copy.with_name("auto-20240110-223000.sqlite3"))
    elif case == "corrupt":
        copy.write_bytes(b"not a database")
    else:
        with closing(sqlite3.connect(copy)) as db:
            db.execute("insert into board_practice_attempts values(999)" if case == "foreign_key"
                       else "drop table board_g")
            db.commit()
    data = s.collect(release, NOW)
    assert data["status"] == "error" and any("backup" in e for e in data["errors"])
    assert data["pages"]["practice/book"] == "ok" and data["db"]["attempts"] == 0


def test_changed_attempt(lab):
    db, _ = lab
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("insert into board_practice_attempts values(19)")
        conn.commit()
    data = s.collect(release, NOW)
    assert data["status"] == "warning" and data["backup"]["integrity"] == "ok"
    assert data["backup"]["changed_tables"] == ["board_practice_attempts"]


def test_partial_and_redaction(lab, monkeypatch):
    db, _ = lab
    db.unlink()
    create_db(db, partial=True)
    original = s.show
    monkeypatch.setattr(s, "show", lambda u, keys: dict(ActiveState="failed", Result="exit-code")
                        if u == s.ARCHIVE else original(u, keys))
    data = s.collect(release, NOW)
    assert data["status"] == "warning" and BAD_COUNT in data["archive"]["issues"]["themes"]
    assert "SHOULD_BE_HIDDEN" not in json.dumps(data)
    assert data["units"][release.UNITS[1]]["ActiveState"] == "active"


@pytest.mark.parametrize("offset", ["+0800", "+08:00"])
def test_journal_correlation(tmp_path, monkeypatch, offset):
    db = tmp_path / "db"
    create_db(db, partial=True)
    prefix = f"2024-01-08T21:40:00{offset} host systemd[1]: "
    start = prefix + "Starting " + s.ARCHIVE + " - archive..."
    fail = prefix + s.ARCHIVE + ": Main process exited, code=exited, status=1/FAILURE"
    lines = [start, prefix + '{"id":19,"trade_date":"2024-01-08"}', fail, start,
             prefix + "Finished " + s.ARCHIVE]
    monkeypatch.setattr(s.subprocess, "check_output", lambda *a, **kw: "\n".join(lines))
    event = s.history(db)
    assert event["start"] == event["time"] == "2024-01-08T21:40:00+08:00"
    assert event["exit"] == 1 and event["id"] == 19 and BAD_COUNT in event["issues"]["themes"]
    lines += [start, prefix + "timeout: SHOULD_BE_HIDDEN", fail]
    event = s.history(db)
    assert event["hint"] == "timeout" and "id" not in event and "SHOULD_BE_HIDDEN" not in str(event)


def test_metrics():
    a = dict(ActiveEnterTimestampMonotonic="1000000", CPUUsageNSec="0")
    b = dict(a, CPUUsageNSec="125000000", MemoryCurrent=str(100 * 2**20), NRestarts="1")
    result = s.cpu_delta((10.5, 100, 5, a), (11, 200, 85, b))
    assert (result["service_cpu_pct_of_core"], result["host_cpu_pct"]) == (25, 20)
    assert (result["uptime_s"], result["service_mib"], result["restarts"]) == (10, 100, 1)
    b["ActiveEnterTimestampMonotonic"] = "5000000"
    with pytest.raises(ValueError):
        s.cpu_delta((10.5, 100, 5, a), (11, 200, 85, b))


def test_isolated_failure(lab, monkeypatch, capsys):
    def fail(*a):
        raise OSError("SHOULD_BE_HIDDEN")
    monkeypatch.setattr(s, "history", fail)
    monkeypatch.setattr(s, "resources", fail)
    monkeypatch.setattr(release, "check_page", lambda route: "ok" if route == "review/report" else fail())
    with pytest.raises(SystemExit) as exc:
        s.run_status(release)
    out = capsys.readouterr().out
    data = json.loads(out)
    assert exc.value.code == 2 and data["status"] == "error" and "SHOULD_BE_HIDDEN" not in out
    assert data["pages"]["review/report"] == "ok" and data["db"]["latest"][1] == 19
    assert "journal:OSError" in data["warnings"]


def test_inactive_timer(lab, monkeypatch):
    original = s.show
    monkeypatch.setattr(s, "show", lambda u, keys: dict(ActiveState="inactive")
                        if u == release.UNITS[2] else original(u, keys))
    data = s.collect(release, NOW)
    assert data["status"] == "error" and data["backup"]["integrity"] == "ok"
