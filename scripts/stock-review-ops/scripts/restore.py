"""Rehearse a trusted snapshot inside a non-root Linux venv. No real systemd writes."""
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

from release import (INDEX, compare, file_sha, fingerprint, inventory, preflight, require,
                     sha, update_sources)


def unpack(bundle, expected, base):
    require(file_sha(bundle)==expected, "Wrong trusted checksum")
    with tarfile.open(bundle, "r:gz") as tar:
        seen = set()
        for item in tar:
            p = Path(item.name)
            require((item.isdir() or item.isfile()) and not p.is_absolute() and ".." not in p.parts
                    and p not in seen, "Unexpected archive path or type")
            seen.add(p)
        tar.extractall(base, filter="data")
    for script in ("pack","deploy"):
        subprocess.run(["bash","-n",base/"usr/local/sbin"/("stock-review-"+script)],check=True)


def configure(base, current):
    # Only remap filesystem locations. Do not register host units or start either timer.
    replacements = {"/var/lib/stock-review": str(base), "/opt/stock-review/current": str(current),
                    "/opt/stock-review/venv": sys.prefix, "/var/cache/stock-review": str(base / "cache"),
                    "/etc/stock-review": str(base / "etc/stock-review"), "/opt/stock-review": str(base)}

    def local(text):
        for src, target in replacements.items():
            text = text.replace(src, target)
        return text

    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    config = base / "etc/stock-review"
    for line in local((config / "env").read_text()).splitlines():
        name, value = line.split("=", 1)
        env[name] = value
    assert env["DATABASE_PATH"] == str(base / "data/stock_analysis.db") and env["PYTHONPATH"] == str(current)
    for item in ("cache", "logs", "backups"):
        (base / item).mkdir()
    deps = (config / "requirements.lock").read_text().splitlines()
    for line in deps:
        name, version = line.split("==")
        assert importlib.metadata.version(name) == version, name
    unitdir = base / "etc/systemd/system"
    units = list(unitdir.glob("stock-review*"))
    assert len(units) == 5
    for unit in units:
        unit.write_text(local(unit.read_text()))
    subprocess.run(["systemd-analyze", "verify", "--man=no", *units], check=True)
    print("validated", len(units), "units and", len(deps), "locked packages", flush=True)
    return env, local((base / "backup.py").read_text())


def serve(base, env, state):
    """Use the real API app on a single ephemeral loopback socket. No user writes."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def fetch(path):
            with opener.open(f"http://127.0.0.1:{port}/api/v1/" + path, timeout=15) as reply:
                assert reply.status == 200
                return reply.read()

        cmd = [sys.executable, "-m", "uvicorn", "src.board_practice:create_app", "--factory", "--fd",
               str(sock.fileno()), "--no-access-log", "--log-level", "error"]
        with subprocess.Popen(cmd, cwd=base, env=env, pass_fds=[sock.fileno()]) as app:
            try:
                assert b'id="screening"' in fetch("board-practice/book")
                report = fetch("board-review/report")
                assert b'id="quality"' in report
                data = json.loads(fetch("board-review/runs/"+str(state["latest"][1])+"/insights"))
                assert "quality_overview" in data
                attempts = json.loads(fetch("board-practice/attempts"))["items"]
                assert len(attempts) == state["attempts"]
                return [sha(fetch("board-practice/attempts/" + str(a["id"]))) for a in attempts]
            finally:
                app.terminate()
                app.wait(timeout=10)


def switch(link, target):
    pending = link.with_name("pending")
    pending.symlink_to(target)
    pending.replace(link)


def rehearse(root, bundle, checksum, request):
    base = root/"restored"
    unpack(bundle,checksum,base)
    source = base/"source"
    current = root/"current"
    switch(current,source)
    env, backup = configure(base,current)
    db = base/"data/stock_analysis.db"
    state = fingerprint(db)
    with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True) as conn:
        page_count = 1+conn.execute("select count(*) from board_archive_runs").fetchone()[0]

    def verify(label):
        subprocess.run([sys.executable,"-m","src.board_review","--export-only"],cwd=base,
                       env=env,check=True,stdout=subprocess.DEVNULL)
        pages = list((base/"reports/board-review").glob("*.html"))
        require(len(pages)==page_count, "Report count mismatch")
        attempts = serve(base,env,state)
        require(fingerprint(db)==state, "Restored database changed")
        print(label, "pages",len(pages),"attempts",len(attempts),"latest",state["latest"], flush=True)
        return attempts

    original = verify("restored")
    if request:
        build = root/"build"
        shutil.copytree(source,build)
        (build/INDEX).parent.mkdir(parents=True)
        (build/"static/stocks.index.json").replace(build/INDEX)
        plan,target = preflight(request,build,source)
        require(plan["files"], "No code change to rehearse")
        print("upgrade",plan["base"][:7],plan["head"][:7],"delta",len(plan["files"]),flush=True)

        def stage():
            compare(inventory(build),target,"staged")
            test_env = dict(env,PYTHONPATH=str(build),DATABASE_PATH=str(root/"test.db"), HOME=str(root))
            tests = sorted((build/"tests").glob("test_board*.py"))
            tests.extend(build/"tests"/name for name in ("test_market_sentiment.py","test_tencent_fetcher.py",
                                                          "test_trading_calendar.py"))
            subprocess.run([sys.executable,"-m","pytest","-q","--disable-warnings","--tb=short",
                            "-p","no:cacheprovider","-m","not network",*tests],cwd=root,env=test_env,check=True)
            switch(current,build)
            require(verify("upgraded")==original, "Practice records differ")
            switch(current,source)
            require(verify("rolled back")==original, "Rollback records differ")
            switch(current,build)
            require(verify("re-upgraded")==original, "Re-upgrade records differ")
        update_sources(build,request["changes"],root/"before",stage,request["before"])
    subprocess.run([sys.executable,"-B","-"],input=backup,cwd=base,env=env,text=True,
                   check=True,stdout=subprocess.DEVNULL)
    saved, = (base/"backups").glob("auto-*.sqlite3")
    require(fingerprint(saved)==state, "Second backup differs")
    print("Verified re-backup", state["hash"],flush=True)


if __name__ == "__main__":
    if not __debug__ or sys.version_info[:2] != (3,12) or sys.prefix == sys.base_prefix or os.geteuid()==0:
        raise SystemExit("Use non-root Linux Python 3.12 venv without -O")
    os.umask(0o077)
    started=time.monotonic()
    bundle=Path(sys.argv[1])
    with tempfile.TemporaryDirectory(prefix="s1-restore-",dir="/tmp") as folder:
        rehearse(Path(folder),bundle,sys.argv[2],json.load(sys.stdin))
    print("Verified and cleaned up in",round(time.monotonic()-started,1),"seconds")
