"""Cross-platform client. Sends trusted helpers over one OpenSSH stdin stream per check."""
import argparse
import base64
from datetime import date
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile

import release as core

HERE = Path(__file__).resolve().parent
CONFIG = Path.home() / ".config/stock-review-ops/config.json"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=12"]


def parse(argv):
    cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig")) if CONFIG.exists() else {}
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("status", "day", "preview", "apply", "pack", "restore"):
        p = sub.add_parser(action, allow_abbrev=False)
        if action != "restore":
            p.add_argument("--host", default=cfg.get("host"), help="OpenSSH host alias")
        if action in ("status", "preview", "apply"):
            p.add_argument("--port", type=int, default=cfg.get("port"), help="Remote loopback HTTP port")
        if action in ("day", "preview", "apply", "restore"):
            p.add_argument("--workspace", type=Path, default=cfg.get("workspace"))
        if action == "day":
            p.add_argument("day", type=date.fromisoformat)
            p.add_argument("--reader", default=cfg.get("reader", "day_reader.py"))
        if action in ("preview", "apply"):
            p.add_argument("--base", required=True)
            p.add_argument("--build", default=cfg.get("build"), help="Linux build checkout path")
            p.add_argument("--include", action="append", default=[])
        if action == "apply":
            p.add_argument("--plan-id", required=True)
        if action == "restore":
            p.add_argument("--bundle", type=Path, required=True)
            p.add_argument("--sha256", required=True)
            p.add_argument("--rehearse-base")
            p.add_argument("--linux-python", default=cfg.get("linux_python"))
    args = parser.parse_args(argv or ["status"])
    if hasattr(args, "host"):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", args.host or ""):
            parser.error("Supply --host using an OpenSSH alias, without username or options")
        if cfg.get("transport", "ssh") != "ssh":
            parser.error("For WSL use the PowerShell entry point or run ops.py inside Linux")
    if hasattr(args, "port") and not (type(args.port) is int and 1 <= args.port <= 65535):
        parser.error("Supply a valid --port")
    if hasattr(args, "build"):
        path = PurePosixPath(args.build or "")
        if not path.is_absolute() or ".." in path.parts or path.name != "daily_stock_analysis":
            parser.error("Supply the absolute Linux --build path ending in daily_stock_analysis")
        args.build = str(path)
    if args.action == "apply" and not re.fullmatch("[0-9a-f]{64}", args.plan_id):
        parser.error("Expected the complete preview --plan-id")
    return args


def ssh(args, program, *params, capture=False):
    # The only optional remote arguments are an ISO date and the literal scheduled.
    cmd = ["ssh", *SSH_OPTS, args.host, "python3", "-", *params]
    result = subprocess.run(cmd, input=program.encode("utf8"),
                            stdout=subprocess.PIPE if capture else None)
    if result.returncode:
        raise SystemExit(result.returncode)
    return result.stdout


def program(args, payload):
    source = (HERE / "release.py").read_text(encoding="utf8")
    source += "\nPORT = " + repr(getattr(args, "port", None)) + "\n"
    if args.action == "status":
        source += (HERE / "status.py").read_text(encoding="utf8")
        return source + "\nrun_status(sys.modules['__main__'])\n"
    if hasattr(args, "build"):
        source += f"BUILD = Path({ascii(args.build)})\n"
    data = base64.b64encode(json.dumps(payload).encode()).decode()
    return source + f"remote(json.loads(base64.b64decode('{data}')))\n"


def project(args):
    if args.workspace:
        root = args.workspace.resolve() / "daily_stock_analysis"
    else:
        root = Path.cwd().resolve()
    core.require((root / "src/board_review.py").is_file(), "Run in project root or pass --workspace")
    os.chdir(root)
    return root


def project_python(repo):
    path = repo / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
    if path.is_file():
        return str(path)
    core.require(sys.prefix != sys.base_prefix, "Activate a project virtual environment")
    return sys.executable


def deploy(args):
    repo = project(args)
    request = core.local(args.base, args.include)
    request["destination"] = [args.host, sys.platform, args.build, args.port]
    changes = request.pop("changes")
    raw = ssh(args, program(args, dict(request, mode="preview")), capture=True)
    plan = json.loads(raw)
    print(json.dumps(plan), flush=True)
    if args.action == "preview":
        return
    core.require(plan["plan_id"] == args.plan_id and plan["plan"]["files"], "Stale or empty plan")
    tests = sorted((repo / "tests").glob("test_board*.py"))
    core.require(tests, "Missing board tests")
    subprocess.run([project_python(repo), "-m", "pytest", "-q", "--disable-warnings",
                    "--tb=short", "-m", "not network", *tests, "tests/test_market_sentiment.py",
                    "tests/test_tencent_fetcher.py", "tests/test_trading_calendar.py"], check=True)
    expected = {k: request[k] for k in ("base", "head", "before", "hashes")}
    core.require(core.local(args.base, args.include) == dict(expected, changes=changes),
                 "Sources changed during local tests")
    ssh(args, program(args, dict(request, changes=changes, mode="apply", apply=args.plan_id)))


def restore(args):
    bundle = args.bundle.resolve(strict=True)
    digest = args.sha256.lower()
    core.require(core.file_sha(bundle) == digest, "Wrong trusted checksum")
    request = None
    if args.rehearse_base:
        project(args)
        request = dict(core.local(args.rehearse_base, []), mode="apply")
    core.require(sys.platform == "linux", "Run restore inside Linux or use restore-check.ps1 with WSL")
    interpreter = args.linux_python or sys.executable
    core.require(interpreter and PurePosixPath(interpreter).is_absolute(), "Set --linux-python")
    subprocess.run([interpreter, "-B", HERE / "restore.py", bundle, digest],
                   input=json.dumps(request).encode(), check=True)


def audit_day(args):
    """Optional project-specific audit. The private evidence stays outside the checkout."""
    repo = project(args)
    audit = repo.parent / "board-review-plan"
    core.require(re.fullmatch(r"[a-zA-Z0-9_]+\.py", args.reader), "Supply a local reader filename")
    checks = [args.reader, "n7_verify.py", "n9_verify.py"]
    core.require(all((audit / name).is_file() for name in checks), "Missing optional day audit scripts")
    day = args.day.isoformat()
    raw = ssh(args, (audit / checks[0]).read_text(encoding="utf-8-sig"), day, "scheduled", capture=True)
    records = [x[8:] for x in raw.splitlines() if x.startswith(b"N9_JSON ")]
    core.require(len(records) == 1, "No unique daily backup evidence")
    info = json.loads(records[0])
    name = info["name"]
    pattern = args.day.strftime("auto-%Y%m%d-") + r"[0-9]{6}\.sqlite3"
    core.require(info["day"] == day and re.fullmatch(pattern, name), "Invalid daily backup")
    folder = audit / "private-backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    target = folder / name
    core.require(not folder.is_symlink() and not target.is_symlink(), "Unsafe backup location")
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            part = Path(tmp) / name
            subprocess.run(["scp", "-q", *SSH_OPTS, f"{args.host}:{core.DATA.as_posix()}/backups/{name}",
                            part], check=True)
            core.require(core.file_sha(part) == info["sha256"], "Transfer checksum failed")
            os.link(part, target)
    core.require(core.file_sha(target) == info["sha256"], "Existing backup differs")
    subprocess.run([project_python(repo), "-B", audit / checks[2], day], input=records[0],
                   env=dict(os.environ, PYTHONPATH=str(repo), PYTHONUTF8="1"), check=True)


def main(argv):
    args = parse(argv)
    if args.action == "restore":
        restore(args)
    elif args.action == "day":
        audit_day(args)
    elif args.action in ("preview", "apply"):
        deploy(args)
    else:
        ssh(args, program(args, {"mode": args.action}))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Operation stopped: {exc}")
