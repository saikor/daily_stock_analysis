"""S1 failure injection. No SSH, production files, or real systemctl calls."""
import base64
import shutil
import sys
import os
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release as r
import restore


@pytest.fixture
def lab(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Linux release simulation requires POSIX symlinks")
    for name in ["LIVE", "BUILD", "DATA"]:
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setattr(r, name, folder)
    (r.DATA / "exports").mkdir()
    db = r.DATA / "fake.db"
    db.write_text("before")
    for name in r.DIRS:
        (r.BUILD / name).mkdir()
    (r.BUILD / r.INDEX).parent.mkdir(parents=True)
    for key in ["src/x.py", r.INDEX, "requirements.txt"]:
        (r.BUILD / key).write_bytes(b"old")

    def install(name):
        dest = r.LIVE / "releases" / name
        shutil.copytree(r.BUILD, dest)
        (dest / "static").mkdir()
        (dest / r.INDEX).replace(dest / "static/stocks.index.json")
        restore.switch(r.LIVE / "current", dest)
        return dest

    old = install("old")
    events = []
    changes = {k: base64.b64encode(b"new").decode() for k in ("src/x.py", "templates/added.js")}
    req = dict(mode="apply", base="base", head="head", before=r.inventory(r.BUILD),
               changes=changes, hashes={k: r.sha(b"new") for k in changes})
    plan, target = r.preflight(req, r.BUILD, old)
    req["apply"] = r.digest(plan)

    def run(cmd, check):
        if cmd[0].endswith("stock-review-deploy"):
            events.append("deploy")
            (r.LIVE / "previous").symlink_to(old)
            install("new")
        else:
            assert cmd == ["systemctl", "restart", r.UNITS[0]]
            events.append("restart")

    monkeypatch.setattr(r.subprocess, "run", run)
    monkeypatch.setattr(r, "pack", lambda: events.append("backup") or {"name": "fake"})
    monkeypatch.setattr(r, "fingerprint", lambda f: f.read_text())
    monkeypatch.setattr(r, "export_and_check", lambda: events.append("web"))
    monkeypatch.setattr(r, "check_idle", lambda **kw: None)
    return (req, old, plan, target, db, "before"), events


def test_success(lab):
    args, events = lab
    r.apply_release(*args)
    assert events == ["backup", "deploy", "web"]
    assert r.inventory(r.active_dir(), True) == r.inventory(r.BUILD) == args[3]
    assert next((r.DATA / "exports").glob("*/activated")).read_text() == "new"


def test_test_failure(lab, monkeypatch):
    args, events = lab

    def fail(*a, **kw):
        raise RuntimeError("pytest")

    monkeypatch.setattr(r.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="pytest"):
        r.apply_release(*args)
    assert r.active_dir() == args[1] and events == ["backup"]
    assert r.inventory(r.BUILD) == args[0]["before"]


@pytest.mark.parametrize("concurrent", [False, True])
def test_health_failure(lab, monkeypatch, concurrent):
    args, events = lab

    def check():
        events.append("web")
        if r.active_dir().name == "new":
            if concurrent:
                args[4].write_text("user edit")
            raise ValueError("bad web")

    monkeypatch.setattr(r, "export_and_check", check)
    with pytest.raises(ValueError, match="rollback blocked" if concurrent else "bad web"):
        r.apply_release(*args)
    assert r.inventory(r.BUILD) == args[0]["before"]
    if concurrent:
        assert args[4].read_text() == "user edit" and r.active_dir().name == "new"
        assert "restart" not in events
    else:
        assert r.active_dir() == args[1] and events[-2:] == ["restart", "web"]


@pytest.mark.parametrize("case", ["empty", "stale", "payload", "build", "current"])
def test_block(lab, case):
    args, events = lab
    req, old, plan = args[:3]
    if case == "empty":
        plan["files"] = {}
        req["apply"] = r.digest(plan)
    elif case == "stale":
        req["apply"] = "0" * 64
    elif case == "payload":
        req["changes"]["src/x.py"] = "AAAA"
    else:
        ((r.BUILD if case == "build" else old) / "src/x.py").write_bytes(b"drift")
    with pytest.raises(ValueError, match="stale plan|Payload changed|drift"):
        r.preflight(req, r.BUILD, old)
        r.apply_release(*args)
    assert not events


def test_concurrent_source(lab, monkeypatch):
    args, _ = lab

    def interrupt(*a, **kw):
        (r.BUILD / "src/x.py").write_bytes(b"another edit")
        raise RuntimeError("abort")

    monkeypatch.setattr(r.subprocess, "run", interrupt)
    with pytest.raises(RuntimeError, match="abort"):
        r.apply_release(*args)
    assert (r.BUILD / "src/x.py").read_bytes() == b"another edit"
    assert not (r.BUILD / "templates/added.js").exists()


@pytest.mark.parametrize("bad", ["src/storage.py", "api/../x.py", "tests/.env.py",
                                 "src/migrations/foo.py", "/etc/env", "requirements.txt"])
def test_scope(bad):
    assert not r.allowed(bad)


def test_busy(monkeypatch):
    monkeypatch.setattr(r, "unit_state", lambda name: "active")
    with pytest.raises(ValueError, match="Active job"):
        r.check_idle()


@pytest.mark.parametrize("case", ["hash", "link", "escape"])
def test_archive(tmp_path, case):
    bundle = tmp_path / "pack.tar.gz"
    with tarfile.open(bundle, "w:gz") as archive:
        member = tarfile.TarInfo("../x" if case == "escape" else "x")
        if case == "link":
            member.type, member.linkname = tarfile.SYMTYPE, "/etc"
        archive.addfile(member)
    digest = "0" * 64 if case == "hash" else r.file_sha(bundle)
    with pytest.raises(ValueError, match="Wrong trusted checksum|Unexpected archive"):
        restore.unpack(bundle, digest, tmp_path / "test")
    assert not (tmp_path / "test").exists()


def test_pack_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "DATA", tmp_path)
    (tmp_path / "exports").mkdir()
    path = tmp_path / "exports/stock-review-20240109-111111.tar.gz"
    path.write_bytes(b"broken")
    Path(str(path) + ".sha256").write_text("0" * 64)
    monkeypatch.setattr(r.subprocess, "check_output", lambda *a, **kw: str(path))
    with pytest.raises(ValueError, match="Backup hash mismatch"):
        r.pack()
