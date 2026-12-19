"""S1. Local Git plan builder and streamed Linux preflight. No server-side installation."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

DIRS = {"src", "api", "data_provider", "templates", "tests", "strategies", "bot"}
INDEX = "apps/dsa-web/public/stocks.index.json"
LIVE = Path("/opt/stock-review")
BUILD = None
PORT = None
DATA = Path("/var/lib/stock-review")
UNITS = ["stock-review.service", "stock-review-archive.timer", "stock-review-backup.timer"]


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def norm(data):
    return data if b"\0" in data else data.replace(b"\r\n", b"\n")


def digest(obj):
    return sha(json.dumps(obj, sort_keys=True, ensure_ascii=True).encode())


def managed(key):
    return (key.split("/")[0] in DIRS or key in (INDEX, "requirements.txt")
            or ("/" not in key and key.endswith(".py")))


def allowed(key):
    return (re.fullmatch(r"(?:[A-Za-z0-9_-]+/)+[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:py|html|css|js)", key)
            and key.split("/")[0] in DIRS and key != "src/storage.py"
            and "/migrations/" not in key and "/__pycache__/" not in key)


def git(*args):
    return subprocess.check_output(["git", "-c", "core.safecrlf=false", *args])


def local(base, extra):
    require(re.fullmatch(r"[a-f0-9]{7,40}", base), "Use a Git commit as base")
    base = git("rev-parse", "--verify", base+"^{commit}").decode().strip()
    head = git("rev-parse", "HEAD").decode().strip()
    git("merge-base", "--is-ancestor", base, head)
    keys = [k.decode() for k in git("ls-tree", "-r", "--name-only", "-z", base).split(b"\0") if k]
    keys = sorted(k for k in keys if managed(k))
    # Hash the actual Git contents, not Windows checkout line endings.
    blobs = subprocess.check_output(
        ["git", "cat-file", "--batch"], input="".join(f"{base}:{k}\n" for k in keys).encode())
    before, pos = {}, 0
    for key in keys:
        idx = blobs.index(b"\n", pos)
        _, kind, size = blobs[pos:idx].split()
        require(kind == b"blob", "Non-file in baseline")
        pos = idx+1
        before[key] = sha(norm(blobs[pos:pos+int(size)]))
        pos += int(size)+1
    untracked = {k.decode() for k in git("ls-files", "-o", "--exclude-standard", "-z").split(b"\0")
                 if k and managed(k.decode())}
    require(untracked == set(extra), "Confirm new runtime files explicitly with -Include: "+str(sorted(untracked)))
    tracked = {k.decode() for k in git("ls-files", "-z").split(b"\0") if k and managed(k.decode())}
    require(set(keys) <= tracked, "Deletion or rename needs a separate release")
    changes = {}
    for k in sorted(tracked | untracked):
        f = Path(k)
        require(f.resolve().is_relative_to(Path.cwd()) and f.is_file() and not f.is_symlink(), "Unsafe file "+k)
        data = norm(f.read_bytes())
        if sha(data) == before.get(k):
            continue
        require(allowed(k), "Needs manual review outside code-only scope: "+k)
        changes[k] = base64.b64encode(data).decode()
    require(sum(map(len, changes.values())) <= 4*1024*1024, "Delta too large for S1")
    hashes = {k:sha(base64.b64decode(v)) for k,v in changes.items()}
    return dict(base=base, head=head, before=before, changes=changes, hashes=hashes)


def inventory(folder, deployed=False):
    require(folder.is_dir(), "Missing tree "+str(folder))
    paths = [folder / "requirements.txt", *folder.glob("*.py")]
    paths.append(folder / ("static/stocks.index.json" if deployed else INDEX))
    for name in sorted(DIRS):
        directory = folder / name
        require(directory.is_dir() and not directory.is_symlink(), "Unsafe source folder")
        for p in directory.rglob("*"):
            if any(x in ("__pycache__", ".pytest_cache") or x.startswith(".env") for x in p.parts):
                continue
            require(not p.is_symlink(), "Unexpected symlink: "+str(p))
            if p.is_file() and not p.name.endswith(".pyc") and ".db" not in p.name:
                paths.append(p)
    result = {}
    for p in paths:
        require(p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(folder.resolve()), "Bad source path")
        k = p.relative_to(folder).as_posix()
        result[INDEX if k == "static/stocks.index.json" else k] = sha(norm(p.read_bytes()))
    return result


def compare(actual, expected, label):
    errors = sorted(k for k in actual.keys() | expected.keys() if actual.get(k) != expected.get(k))
    require(not errors, f"{label} drift ({len(errors)}): {errors[:8]}")


def preflight(request, build, active):
    old = request["before"]
    compare(inventory(build), old, "build")
    compare(inventory(active, True), old, "current")
    target = dict(old)
    for k, expected in request["hashes"].items():
        require(allowed(k), "Unsafe code path")
        f = build / k
        require(f.parent.is_dir() and f.resolve().is_relative_to(build.resolve()) and not f.is_symlink(),
                "Missing or unsafe parent: "+k)
        require(f.exists() == (k in old), "Unexpected path: "+k)
        require(re.fullmatch("[0-9a-f]{64}", expected), "Bad digest")
        target[k] = expected
    if request.get("mode") == "apply":
        require({k:sha(base64.b64decode(v,validate=True)) for k,v in request["changes"].items()}
                == request["hashes"], "Payload changed")
    plan = dict(release=active.name, destination=request.get("destination"),
                base=request["base"], head=request["head"], count=len(old),
                tree=digest(old), target=digest(target), files=request["hashes"])
    return plan, target


def fingerprint(path, *, details=False):
    with sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        require(db.execute("pragma integrity_check").fetchall() == [("ok",)], "SQLite integrity failed")
        require(not db.execute("pragma foreign_key_check").fetchone(), "Foreign keys failed")
        names = [r[0] for r in db.execute("select name from sqlite_master where type='table' and name glob 'board_*'")]
        require(len(names) == 9, "Review database schema before continuing")
        tables = {}
        for name in sorted(names):
            require(re.fullmatch("board_[a-z_]+", name), "Unexpected table")
            h = hashlib.sha256()
            for row in db.execute('select * from "'+name+'" order by rowid'):
                h.update(repr(row).encode()+b"\n")
            tables[name] = h.hexdigest()
        latest = db.execute("select trade_date,id from board_archive_runs "
                            "order by trade_date desc,id desc limit 1").fetchone()
        state = dict(hash=digest(tables), latest=latest, attempts=db.execute(
            "select count(*) from board_practice_attempts").fetchone()[0])
        if details:
            state["tables"] = tables
        return state


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    tmp = Path(f.name)
    tmp.chmod(path.stat().st_mode & 0o777 if path.exists() else 0o644)
    tmp.replace(path)


def update_sources(build, changes, saved, action, before):
    """Restores only files this transaction replaced. Never restore a live database."""
    originals, written = {}, {}
    try:
        for k, encoded in changes.items():
            require(allowed(k), "Invalid source path")
            f = build/k
            require(f.resolve().is_relative_to(build.resolve()) and not f.is_symlink(), "Invalid target")
            originals[k] = f.read_bytes() if f.exists() else None
            actual = sha(norm(originals[k])) if originals[k] is not None else None
            require(actual == before.get(k), "Concurrent source change: "+k)
            if originals[k] is not None:
                dest = saved/k
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(originals[k])
            data = base64.b64decode(encoded, validate=True)
            atomic(f, data)
            written[k] = sha(data)
        return action()
    except BaseException:
        for k, h in written.items():
            f = build/k
            if not f.is_symlink() and f.is_file() and file_sha(f) == h:
                if originals[k] is None:
                    f.unlink()
                else:
                    atomic(f, originals[k])
        raise


def unit_state(name):
    return subprocess.check_output(["systemctl","show",name,"-p","ActiveState","--value"],text=True).strip()


def check_idle(rollback=False):
    require(all(unit_state(u) == "active" for u in (UNITS[1:] if rollback else UNITS)), "Web or timer inactive")
    for name in ("stock-review-archive.service", "stock-review-backup.service"):
        require(unit_state(name) in ("inactive","failed"), "Active job: "+name)
    for unit in UNITS[1:]:
        alarm = subprocess.check_output(["systemctl","show",unit,"-p","NextElapseUSecRealtime","--value"],
                                        text=True).strip()
        require(alarm.endswith(" CST") and time.strftime("%z") == "+0800","Check Shanghai timer timezone")
        epoch = int(subprocess.check_output(["date","-d",alarm[:-4]+" +0800","+%s"]))
        require(epoch-time.time() > 600, "Wait for scheduled job: "+unit)


PAGES = {"review/report": b'id="quality"', "practice/book": b'id="watch-refresh"'}


def check_page(route):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{PORT}/api/v1/board-"+route, timeout=15) as response:
        require(response.status == 200 and PAGES[route] in response.read(), "Page check failed: "+route)
    return "ok"


def health():
    for route in PAGES:
        check_page(route)


def active_dir():
    current = LIVE/"current"
    path = current.resolve(strict=True)
    require(current.is_symlink() and path.parent == LIVE/"releases", "Bad current link")
    return path


def pack():
    path = Path(subprocess.check_output(["/usr/local/sbin/stock-review-pack"], text=True).strip().splitlines()[-1])
    require(path.parent == DATA/"exports" and re.fullmatch(r"stock-review-[0-9]{8}-[0-9]{6}\.tar\.gz",path.name),
            "Unexpected pack path")
    checksum = file_sha(path)
    require(Path(str(path)+".sha256").read_text().split()[0]==checksum,"Backup hash mismatch")
    return dict(name=path.name, sha256=checksum)


def export_and_check():
    subprocess.run(["runuser","-u","stock-review","--","env","PYTHONPATH="+str(active_dir()),
                    "PYTHONDONTWRITEBYTECODE=1","HOME=/var/cache/stock-review","STOCK_INDEX_REMOTE_UPDATE_ENABLED=false",
                    "DATABASE_PATH="+str(DATA/"data/stock_analysis.db"),str(LIVE/"venv/bin/python"),
                    "-m","src.board_review","--export-only"], cwd=DATA, check=True)
    require(b'id="quality"' in (DATA/"reports/board-review/index.html").read_bytes(), "Export failed")
    health()


def apply_release(request, active, plan, target, db, state):
    check_idle()
    require(request.get("apply") == digest(plan) and plan["files"], "Missing or stale plan")
    require(shutil.disk_usage(DATA).free >= 512*1024**2 + 3*db.stat().st_size, "Low free space")
    migration = pack()
    print("Verified migration backup", json.dumps(migration),flush=True)
    check_idle()
    require(active_dir() == active and fingerprint(db) == state, "Changed during backup")
    require(preflight(request, BUILD, active)[0] == plan, "Preflight changed")
    saved = DATA/"exports"/("s1-"+time.strftime("%Y%m%d-%H%M%S")+"-"+digest(plan)[:12])
    saved.mkdir(mode=0o700)
    (saved/"plan.json").write_text(json.dumps(dict(plan=plan, data=state, migration=migration),indent=2))
    print("Checkpoint",saved,flush=True)

    def deploy():
        compare(inventory(BUILD),target,"staged")
        require(active_dir() == active, "Concurrent deployment")
        subprocess.run(["/usr/local/sbin/stock-review-deploy"],check=True)
        current = active_dir()
        require(current != active and (LIVE/"previous").resolve() == active, "Unexpected activation")
        compare(inventory(current,True),target,"activated")
        export_and_check()
        require(fingerprint(db)==state,"Database changed; inspect independently")
        check_idle()
        return current.name

    try:
        name = update_sources(BUILD,request["changes"],saved/"source",deploy,request["before"])
    except BaseException:
        current = active_dir()
        if current != active:
            require((LIVE/"previous").resolve() == active, "Unexpected previous; manual inspection required")
            compare(inventory(current,True), target, "rollback guard")
            require(fingerprint(db)==state, "Database changed; automatic rollback blocked")
            check_idle(rollback=True)
            pending = LIVE/(".s1-rollback-"+str(os.getpid()))
            pending.symlink_to(active)
            pending.replace(LIVE/"current")
            subprocess.run(["systemctl","restart",UNITS[0]],check=True)
            export_and_check()
            print("Reverted code",active.name,flush=True)
        raise
    (saved/"activated").write_text(name)
    print("Verified activation",name,"database unchanged")


def remote(request):
    import fcntl
    os.umask(0o077)
    mode = request.get("mode")
    db = DATA/"data/stock_analysis.db"
    if mode == "preview":
        active = active_dir()
        plan,_ = preflight(request,BUILD,active)
        free = shutil.disk_usage(DATA).free
        require(free >= 512*1024**2 + 3*db.stat().st_size, "Low free space")
        check_idle()
        health()
        print(json.dumps(dict(plan=plan, plan_id=digest(plan), free_mib=free//1048576, db=fingerprint(db))),
              flush=True)
        return
    require(mode in ("pack","apply"),"Invalid operation")
    with open("/run/lock/stock-review-s1.lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_idle()
        state = fingerprint(db)
        if mode=="pack":
            print(json.dumps(pack()))
            return
        active = active_dir()
        plan,target = preflight(request,BUILD,active)
        apply_release(request,active,plan,target,db,state)
