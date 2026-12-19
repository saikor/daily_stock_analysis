"""S1.1 read-only checks. Streamed with release.py in one SSH session."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time

SHANGHAI = timezone(timedelta(hours=8))
ARCHIVE = "stock-review-archive.service"
BACKUP = "stock-review-backup.service"


def show(unit, keys):
    output = subprocess.check_output(
        ["systemctl", "show", unit, "--property=" + ",".join(keys)],
        text=True, timeout=8, env=dict(os.environ, LC_ALL="C"))
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def cpu_sample(unit):
    props = show(unit, ["CPUUsageNSec", "ActiveEnterTimestampMonotonic", "MemoryCurrent", "NRestarts"])
    # guest and guest_nice are already included in user and nice.
    ticks = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    return time.monotonic(), sum(ticks), ticks[3] + ticks[4], props


def cpu_delta(first, second):
    t0, total0, idle0, a = first
    t1, total1, idle1, b = second
    elapsed, ticks = t1 - t0, total1 - total0
    entered = int(b["ActiveEnterTimestampMonotonic"]) / 1e6
    usage = int(b["CPUUsageNSec"]) - int(a["CPUUsageNSec"])
    if (elapsed <= 0 or ticks <= 0 or usage < 0 or not 0 < entered <= t1
            or a["ActiveEnterTimestampMonotonic"] != b["ActiveEnterTimestampMonotonic"]):
        raise ValueError("Invalid sample or service restarted")
    return dict(sample_s=round(elapsed, 2), host_cpu_pct=round(100 * (1 - (idle1-idle0)/ticks), 2),
                service_cpu_pct_of_core=round(usage / 1e7 / elapsed, 2),
                service_mib=round(int(b["MemoryCurrent"]) / 2**20, 1),
                uptime_s=int(t1 - entered), restarts=int(b["NRestarts"]))


def resources(unit):
    first = cpu_sample(unit)
    time.sleep(0.5)
    result = cpu_delta(first, cpu_sample(unit))
    mem = dict(re.findall(r"^(MemTotal|MemAvailable):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M))
    result.update(total_mib=int(mem["MemTotal"])//1024, available_mib=int(mem["MemAvailable"])//1024)
    return result


def reason(text):
    """Do not expose arbitrary provider messages, URLs, credentials or tracebacks."""
    if re.fullmatch(r"gn_[a-z0-9_]{1,40}: invalid separate member count", text):
        return text
    for pattern, label in [(r"timeout|timed out", "timeout"), (r"\b429\b", "rate_limit"),
                           (r"connection|dns|name resolution", "connection_error"),
                           (r"disk is full|no space left", "disk_full"),
                           (r"database is locked", "database_locked"),
                           (r"permission denied", "permission_denied"),
                           (r"invalid|mismatch", "validation_error")]:
        if re.search(pattern, text, re.I):
            return label
    return "unclassified"


def archive_info(db, run_id):
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        day, raw = conn.execute("SELECT trade_date,summary FROM board_archive_runs WHERE id=?",
                                (run_id,)).fetchone()
    run = json.loads(raw)
    issues = {}
    for name in ("closed", "broken", "news", "themes"):
        item = run["sources"].get(name, {})
        if item.get("status") != "ok" or item.get("errors"):
            issues[name] = sorted({reason(str(x)) for x in item.get("errors", [])})[:3] or ["incomplete"]
    quality = run.get("quality")
    info = dict(day=day, id=run_id, quality=quality if quality in ("complete", "partial") else "unknown",
                issues=issues)
    for key in ("closed", "broken", "theme_count", "member_count"):
        if type(run.get(key)) is int:
            info[key] = run[key]
    return info


def last_failure(lines):
    """Tie events to one invocation. Never borrow an older archive for a failed new job."""
    job = failure = None
    for line in lines:
        if "]: " not in line:
            continue
        msg = line.split("]: ", 1)[1]
        if msg.startswith("Starting " + ARCHIVE):
            job = {"start": datetime.fromisoformat(line.split()[0]).isoformat()}
        elif msg.startswith(ARCHIVE + ": Main process exited"):
            code = re.search(r"status=(\d+)", msg)
            stamp = datetime.fromisoformat(line.split()[0]).isoformat()
            failure = dict(job or {}, time=stamp, exit=int(code[1]) if code else None)
            job = None
        elif msg.startswith("Finished " + ARCHIVE):
            job = None
        elif job is not None:
            if msg.startswith("{"):
                try:
                    event = json.loads(msg)
                except ValueError:
                    continue
                if type(event.get("id")) is int and "trade_date" in event:
                    job["id"] = event["id"]
                bars = event.get("daily_bars")
                if isinstance(bars, dict) and type(bars.get("failed")) is int and bars["failed"]:
                    job["failed_bars"] = bars["failed"]
            elif reason(msg) != "unclassified":
                job["hint"] = reason(msg)
    return failure


def history(db):
    logs = subprocess.check_output(["journalctl", "-u", ARCHIVE, "-o", "short-iso", "--no-pager",
                                    "--since=-7days", "-n", "400"], text=True, timeout=10,
                                   env=dict(os.environ, LC_ALL="C"), errors="replace")
    failed = last_failure(logs.splitlines())
    if failed and "id" in failed:
        info = archive_info(db, failed["id"])
        failed.update(issues=info["issues"], quality=info["quality"])
    return failed


def inspect_backup(folder, now, live, fingerprint):
    latest = None
    for p in folder.glob("auto-*.sqlite3"):
        if not re.fullmatch(r"auto-\d{8}-\d{6}\.sqlite3", p.name):
            continue
        stamp = datetime.strptime(p.name, "auto-%Y%m%d-%H%M%S.sqlite3").replace(tzinfo=SHANGHAI)
        if latest is None or stamp > latest[0]:
            latest = stamp, p
    due = now.replace(hour=22, minute=30, second=0, microsecond=0)
    if now < due:
        due -= timedelta(days=1)
    grace = now < due + timedelta(minutes=5)
    result = dict(due=due.isoformat(), status="pending" if grace else "missing")
    if not latest:
        return result
    stamp, path = latest
    if path.is_symlink() or not path.is_file() or stamp > now:
        return dict(result, status="invalid_file")
    result.update(name=path.name, age_min=int((now-stamp).total_seconds()//60), bytes=path.stat().st_size)
    if stamp >= due:
        result["status"] = "current"
    elif not grace:
        result["status"] = "stale"
    try:
        copy = fingerprint(path, details=True)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return dict(result, integrity="failed", error=type(exc).__name__)
    result.update(integrity="ok", latest=copy["latest"], attempts=copy["attempts"])
    if live is not None:
        result["changed_tables"] = sorted(k for k in live.keys() | copy["tables"].keys()
                                          if live.get(k) != copy["tables"].get(k))
    return result


def collect(core, now):
    errors, warnings = [], []
    report = {"checked_at": now.isoformat(timespec="seconds"), "errors": errors, "warnings": warnings}

    def probe(key, operation, *, optional=False):
        try:
            return operation()
        except Exception as exc:
            # Keep independent checks available even when a unit or SQLite file is broken.
            (warnings if optional else errors).append(key + ":" + type(exc).__name__)
            return None

    report["release"] = probe("release", lambda: core.active_dir().name)
    report["free_mib"] = probe("storage", lambda: shutil.disk_usage(core.DATA).free // 2**20)
    report["resources"] = probe("resources", lambda: resources(core.UNITS[0]), optional=True)
    units = report["units"] = {}
    for unit in core.UNITS + [ARCHIVE, BACKUP]:
        keys = ["ActiveState"]
        if unit.endswith(".timer"):
            keys.append("NextElapseUSecRealtime")
        if unit in (ARCHIVE, BACKUP):
            keys += ["Result", "ExecMainStatus", "ExecMainStartTimestamp", "ExecMainExitTimestamp"]
        values = probe(unit, lambda: show(unit, keys))
        if values is None:
            continue
        units[unit] = values
        if unit in core.UNITS:
            if values.get("ActiveState") != "active":
                errors.append(unit + ":inactive")
            if unit.endswith(".timer") and values.get("NextElapseUSecRealtime") in (None, "", "n/a"):
                warnings.append(unit + ":no_next_trigger")
        elif values.get("ActiveState") in ("activating", "active", "deactivating"):
            warnings.append(unit + ":in_progress")
        elif values.get("ActiveState") == "failed" or values.get("Result") != "success":
            warnings.append(unit + ":last_job_failed")

    report["pages"] = {route: probe(route, lambda: core.check_page(route)) for route in core.PAGES}
    db = core.DATA / "data/stock_analysis.db"
    state = probe("live_db", lambda: core.fingerprint(db, details=True))
    tables = state.pop("tables") if state else None
    report["db"] = state
    if state and state["latest"]:
        info = report["archive"] = probe("archive", lambda: archive_info(db, state["latest"][1]))
        if info and (info["quality"] != "complete" or info["issues"]):
            warnings.append("archive_incomplete")
    elif state:
        warnings.append("no_archive")
    report["last_failure_7d"] = probe("journal", lambda: history(db), optional=True)
    copy = report["backup"] = probe("backup", lambda: inspect_backup(
        core.DATA / "backups", now, tables, core.fingerprint))
    if copy:
        if copy["status"] == "pending":
            warnings.append("backup_pending")
        elif copy["status"] != "current":
            errors.append("backup_" + copy["status"])
        if copy.get("integrity") == "failed":
            errors.append("backup_check_failed")
        if copy.get("changed_tables"):
            warnings.append("changes_since_backup")
    report["status"] = "error" if errors else "warning" if warnings else "ok"
    return report


def run_status(core):
    report = collect(core, datetime.now(SHANGHAI))
    print(json.dumps(report, ensure_ascii=True, separators=(",", ":")), flush=True)
    if report["errors"]:
        raise SystemExit(2)
