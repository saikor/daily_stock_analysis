"""One-shot close archive. Run from the checkout with python -m src.board_review."""

import argparse
from datetime import date, time, timedelta
import json
from pathlib import Path
import sys
from time import sleep

from src.core.trading_calendar import get_market_now
from src.repositories import board_archive as repo
from src.services.board_archive import collect
from src.services.board_followup import fill_followups
from src.services.board_prices import fill_prices
from src.services.board_report import export
from src.services.market_sentiment import trading_sessions
from src.storage import DatabaseManager


def _summary(run):
    fields = ("trade_date", "id", "action", "quality", "closed", "broken",
              "attributed_count", "evidence_count", "theme_count", "member_count")
    result = {k: run[k] for k in fields}
    result["sources"] = {k: v["status"] for k, v in run["sources"].items()}
    gaps = run["sources"].get("news", {}).get("attribution_gaps")
    if gaps:
        result["attribution_gaps"] = gaps
    if run.get("collection_attempt"):
        result["collection_attempt"] = run["collection_attempt"]
    return result


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Collect verified A-share closing records into the configured SQLite DB")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--date", type=date.fromisoformat, help="One closed trading day YYYY-MM-DD")
    mode.add_argument("--backfill", type=int, choices=range(1, 21), help="Fill missing pools in the latest N sessions")
    mode.add_argument("--export-only", action="store_true", help="Refresh the local browser report without network")
    mode.add_argument("--fill-prices", type=int, choices=range(1, 21),
                      help="Fill daily quotes for the latest N archived sessions and rebuild reports")
    parser.add_argument("--skip-prices", action="store_true", help="Only collect closing pools and evidence")
    parser.add_argument("--price-source", choices=("auto", "sina"), default="auto",
                        help="Use the default providers or explicitly request Sina for recent missing prices")
    parser.add_argument("--themes", type=int, choices=range(1, 21), default=20)
    parser.add_argument("--output", type=Path, default=Path("reports") / "board-review")
    args = parser.parse_args(argv)
    if args.fill_prices and args.skip_prices:
        parser.error("--skip-prices conflicts with --fill-prices")
    return args


def main(argv=None):
    args = _parse_args(argv)
    database = DatabaseManager.get_instance()
    days = []
    price_days = []
    if args.fill_prices:
        with database.session_scope() as session:
            saved_dates = {date.fromisoformat(v["trade_date"]) for v in repo.history(session, limit=None)}
        price_days = sorted(saved_dates)[-args.fill_prices:]
    elif not args.export_only:
        now = get_market_now("cn")
        today = now.date()
        if args.backfill:
            end = today if now.time() >= time(15, 30) else today - timedelta(days=1)
            days = trading_sessions(end - timedelta(days=65), end)[-args.backfill:]
            with database.session_scope() as session:
                days = [d for d in days if not any(
                    r["closed"] is not None and r["broken"] is not None
                    for r in repo.history(session, day=d, limit=None)
                )]
        elif args.date:
            days = [args.date]
        elif now.time() < time(15, 30) or not trading_sessions(today, today):
            print("Skipped: no completed A-share session today.")
            return 0
        else:
            days = [today]

    status = 0
    for index, day in enumerate(days):
        if index:
            sleep(1)
        try:
            result = collect(database, day, theme_limit=args.themes)
        except (RuntimeError, ValueError) as exc:
            print(f"Archive failed for {day}: {exc}", file=sys.stderr)
            status = 1
            continue
        print(json.dumps(_summary(result)), flush=True)
        if not args.skip_prices:
            price_days.append(day)
        if ((not result["is_backfill"] and result["quality"] != "complete")
                or any(source["status"] not in ("ok", "no_historical_membership") for source in result["sources"].values())):
            status = 1
    if price_days:
        prices = fill_prices(database, price_days, sina_only=args.price_source == "sina")
        print(json.dumps({"daily_bars": prices}), flush=True)
        if prices["failed"]:
            status = 1
        if not prices["stopped"] and args.price_source == "auto":
            followups = fill_followups(database, price_days)
            if followups["requested"]:
                print(json.dumps({"practice_bars": followups}), flush=True)
            if followups["failed"]:
                status = 1
    output = export(database, args.output, rebuild=bool(args.export_only or args.fill_prices), refresh_days=price_days)
    if not output:
        print("No saved runs.", file=sys.stderr)
        return 1
    print(f"Report: {output.resolve()}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
