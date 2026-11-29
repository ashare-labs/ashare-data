"""Collect, publish and query immutable index/industry membership snapshots."""

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from ashare_data.core.model import DataError
from ashare_data.product.membership import ReleasedMembership
from ashare_data.storage.market_release import MarketRelease, atomic_write, canonical
from ashare_data.storage.membership_release import publish


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ashare-data membership")
    subs = parser.add_subparsers(dest="command", required=True)

    def stage(sub):
        sub.add_argument("--staging", type=Path, required=True)

    def formal(sub):
        sub.add_argument("--release-root", type=Path, required=True)

    def scope(sub):
        sub.add_argument("kind", choices=["csi_index", "sw_industry"])
        sub.add_argument("group")

    def collection(sub):
        stage(sub)
        sub.add_argument("--benchmark", action="append", metavar="CODE=COUNT")
        sub.add_argument("--industry-level", action="append", type=int, choices=(1, 2, 3))
        sub.add_argument("--industry-group", action="append", metavar="CODE.SI=LEVEL")
        sub.add_argument("--no-industry", action="store_true")

    collection(subs.add_parser("collect", help="Retain the current live observations and failures"))
    run = subs.add_parser("run", help="Collect and publish; scheduled command")
    collection(run)
    formal(run)
    run.add_argument("--due", action="store_true", help="Capture when due and retry deferred publication")
    run.add_argument("--calendar-db", type=Path, help="Daily updater control DB with verified sessions/closures")
    historical = subs.add_parser("backfill", help="Stage a reviewed dated archive without a network request")
    stage(historical)
    historical.add_argument("archive", type=Path)

    write = subs.add_parser("publish", help="Append staged observations using the formal release writer")
    stage(write)
    formal(write)

    for command in ("read", "coverage"):
        read = subs.add_parser(command)
        formal(read)
        scope(read)
        read.add_argument("--release-id", type=int)
        read.add_argument("--manifest-sha256")
        if command == "coverage":
            read.add_argument("days", nargs="+", metavar="DATE")
        else:
            read.add_argument("--date", required=True)
            read.add_argument("--as-of", required=True, help="Timestamp with offset; no future knowledge")
            read.add_argument("--exact", action="store_true", help="Do not carry prior observations")
    args = parser.parse_args(argv)

    def flush(*, scheduled=False):
        return publish(args.release_root, sorted((args.staging / "snapshots").glob("*.json")),
                       defer_if_unavailable=scheduled)

    try:
        failed = False
        if args.command in {"collect", "run"}:
            due = getattr(args, "due", False)
            latest = args.staging / "scheduled-latest.json"
            saved = {}
            if due:
                try:
                    saved = json.loads(latest.read_bytes())
                except FileNotFoundError:
                    pass
            from ashare_data.providers.free_updates.membership_history import BENCHMARKS, collect

            def config(values):
                return None if values is None else {
                    code: int(meaning) for code, meaning in (pair.split("=", 1) for pair in values)
                }

            industry = config(args.industry_group)
            levels = () if args.no_industry else (
                args.industry_level or (sorted(set(industry.values())) if industry else [1, 2, 3]))
            benchmarks = config(args.benchmark)
            completed = set()
            if due:
                now = datetime.now(ZoneInfo("Asia/Shanghai"))
                today = now.date().isoformat()
                same_day = saved.get("collection_day") == today
                if same_day:
                    pending = set(saved.get("retry_benchmarks", ()))
                    benchmarks = {k: v for k, v in (benchmarks if benchmarks is not None else BENCHMARKS).items()
                                  if k in pending}
                    completed = set(saved.get("completed_industry", ()))
                has_work = (not same_day or benchmarks or saved.get("retry_industry", False))
                if now.hour < 18 or not has_work or not _session_due(args.release_root, args.calendar_db, now):
                    if saved.get("publication", {}).get("deferred"):
                        saved["publication"] = flush(scheduled=True)
                        atomic_write(latest, canonical(saved))
                        print(json.dumps(saved, ensure_ascii=False))
                    return 0
                if same_day and not saved.get("retry_industry", False):
                    levels, industry = (), None
            result = collect(args.staging, benchmarks=benchmarks, industry_levels=levels,
                             industry_groups=industry, skip_industry=completed)
            failures = [r for r in result["captures"] if r["status"] != "received"]
            if due:
                completed.update(r["group"] for r in result["captures"]
                                 if r["kind"] == "sw_industry" and r["status"] == "received")
                compact = {"collection_day": today, "completed_industry": sorted(completed),
                           "retry_benchmarks": sorted(r["group"] for r in failures if r["kind"] == "csi_index"),
                           "retry_industry": bool(result["discovery_errors"]) or any(
                               r["kind"] == "sw_industry" for r in failures),
                           "publication": {"deferred": True, "reason": "pending"}}
                atomic_write(latest, canonical(compact))
            if args.command == "run":
                result["publication"] = flush(scheduled=True)
            if due:
                compact["publication"] = result["publication"]
                atomic_write(latest, canonical(compact))
            failed = bool(result["discovery_errors"] or failures)
        elif args.command == "backfill":
            from ashare_data.providers.free_updates.membership_history import stage_historical

            result = {"path": str(stage_historical(args.staging, args.archive))}
        elif args.command == "publish":
            result = flush()
        else:
            read = ReleasedMembership(args.release_root, args.release_id,
                                      manifest_sha256=args.manifest_sha256)
            if args.command == "read":
                result = read.snapshot(args.kind, args.group, date=args.date, as_of=args.as_of, exact=args.exact)
                failed = result["status"] != "received"
            else:
                result = read.coverage(args.kind, args.group, days=args.days)
        print(json.dumps(result, ensure_ascii=False))
        return 1 if failed else 0
    except (DataError, ValueError, TypeError, KeyError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


def _session_due(release_root, calendar_db, now):
    from ashare_data.product.collection_status import calendar, collector_calendar

    today = now.date().isoformat()
    try:
        formal = calendar(MarketRelease(release_root))
        if today in formal:
            return formal[today]
    except (DataError, sqlite3.Error, OSError, ValueError):
        # Missing storage must not block local staging.
        pass
    return collector_calendar(calendar_db, now).get(today, now.weekday() < 5)


if __name__ == "__main__":
    raise SystemExit(main())
