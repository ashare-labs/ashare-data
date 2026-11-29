"""Single-run all-market increments, gap reporting, and formal MarketRelease ingestion."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import plistlib
import sys

from ashare_data.market.benchmarks import BENCHMARKS, DEFAULT_BENCHMARKS
from ashare_data.market.increment import DEFAULT_MINUTE_WINDOW, minute_window
from ashare_data.storage.daily_increment import IncrementStore, initialize, rebind_config


def parser():
    p = argparse.ArgumentParser(prog="ashare-data daily-update", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Create a separate updater root; no deployment changes")
    init.add_argument("--root", required=True)
    init.add_argument("--sdk-path", required=True)
    init.add_argument("--seed-directory")
    init.add_argument("--base-binding")
    init.add_argument("--release-root", help="Bind dynamically to CURRENT.json of a MarketRelease")
    init.add_argument("--cmes-raw-root", help="Optional CMES raw package root for gap supplements")
    init.add_argument("--minute-window", type=int, default=DEFAULT_MINUTE_WINDOW)
    init.add_argument("--interval", type=float, default=1)
    init.add_argument("--timeout", type=int, default=90)
    init.add_argument("--budget-gib", type=float, default=8)
    init.add_argument("--reserve-gib", type=float, default=50)
    init.add_argument("--ready-time", default="20:30", help="Asia/Shanghai; applies to --due")
    init.add_argument("--retry-window-days", type=int, default=10)
    init.add_argument(
        "--daily-sources",
        nargs="+",
        choices=["baostock", "sohu"],
        default=["baostock", "sohu"],
    )
    init.add_argument("--benchmarks", nargs="*", choices=BENCHMARKS, default=DEFAULT_BENCHMARKS)
    run = sub.add_parser("run", help="Run once; repeat the same command to recover")
    run.add_argument("--root", required=True)
    when = run.add_mutually_exclusive_group(required=True)
    when.add_argument("--date")
    when.add_argument("--due", action="store_true")
    run.add_argument("--phase", choices=["all", "prepare", "minute", "close", "benchmark"], default="all")
    run.add_argument("--max-minute-jobs", type=int)
    run.add_argument("--retry-sources", action="store_true")
    run.add_argument("--publish", action="store_true", help="Publish completed days to MarketRelease")
    run.add_argument(
        "--publish-if-mounted",
        action="store_true",
        help="Publish if target MarketRelease volume is mounted, otherwise stage locally",
    )
    run.add_argument("--release-root")
    run.add_argument("--run-report", type=Path, help="Write an atomic last-run state file")
    status = sub.add_parser("status")
    status.add_argument("--root", required=True)
    status.add_argument("--date", required=True)
    gaps = sub.add_parser("gaps", help="Summarize daily and minute coverage and window_expired gaps")
    gaps.add_argument("--root", required=True)
    schedule = sub.add_parser(
        "schedule", help="Print a launchd configuration; never install or start it"
    )
    schedule.add_argument("--root", required=True)
    schedule.add_argument("--interval-seconds", type=int, default=3600)
    candidate = sub.add_parser(
        "candidate", help="Create an isolated standard release with pinned source rules"
    )
    candidate.add_argument("--root", required=True)
    candidate.add_argument("--date", required=True)
    candidate.add_argument("--output", required=True)
    publish = sub.add_parser(
        "publish", help="Atomically append collected increments onto a MarketRelease"
    )
    publish.add_argument("--root", required=True)
    publish.add_argument("--release-root")
    publish.add_argument("--dates", nargs="*")
    publish.add_argument("--if-mounted", action="store_true")
    publish.add_argument("--no-compact-staging-metadata", action="store_true")
    cfg_cmd = sub.add_parser(
        "configure", help="Update host bindings and lookback window on an existing updater root"
    )
    cfg_cmd.add_argument("--root", required=True)
    cfg_cmd.add_argument("--sdk-path")
    cfg_cmd.add_argument("--seed-directory")
    cfg_cmd.add_argument("--release-root")
    cfg_cmd.add_argument("--cmes-raw-root")
    cfg_cmd.add_argument("--retry-window-days", type=int)
    cfg_cmd.add_argument("--budget-gib", type=float)
    cfg_cmd.add_argument("--reserve-gib", type=float)
    cfg_cmd.add_argument("--ready-time")
    cfg_cmd.add_argument("--benchmarks", nargs="*", choices=BENCHMARKS)
    return p


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    if args.command == "init":
        if (
            args.interval < 0
            or args.budget_gib <= 0
            or args.reserve_gib < 0
            or args.timeout <= 0
            or not 1 <= args.retry_window_days <= 366
        ):
            p.error("invalid resource/source limits")
        if args.base_binding and args.release_root:
            p.error("choose either --base-binding or --release-root")
        datetime.strptime(args.ready_time, "%H:%M")
        if args.release_root:
            base = {"root": str(Path(args.release_root).expanduser().resolve()), "mode": "current"}
        elif args.base_binding:
            base = json.loads(Path(args.base_binding).read_bytes())["market_release"]
        else:
            base = None
        config = dict(
            sdk_path=str(Path(args.sdk_path).expanduser().resolve()),
            seed_directory=str(Path(args.seed_directory).expanduser().resolve())
            if args.seed_directory
            else None,
            cmes_raw_root=str(Path(args.cmes_raw_root).expanduser().resolve())
            if args.cmes_raw_root
            else None,
            base_release=base,
            minute_window=minute_window(args.minute_window),
            interval=args.interval,
            timeout=args.timeout,
            budget_bytes=int(args.budget_gib * 1024**3),
            free_reserve_bytes=int(args.reserve_gib * 1024**3),
            ready_time=args.ready_time,
            timezone="Asia/Shanghai",
            daily_sources=args.daily_sources,
            benchmark_securities=list(dict.fromkeys(args.benchmarks)),
            retry_window_days=args.retry_window_days,
            minute_workers=2,
        )
        print(json.dumps({"root": str(initialize(args.root, config)), "config": config}, ensure_ascii=False))
    elif args.command == "status":
        store = IncrementStore(args.root)
        try:
            print(json.dumps(store.report(args.date), ensure_ascii=False))
        finally:
            store.close()
    elif args.command == "gaps":
        from ashare_data.storage.increment_release import gap_summary

        store = IncrementStore(args.root)
        try:
            summary, _ = gap_summary(store)
            print(json.dumps(summary, ensure_ascii=False))
        finally:
            store.close()
    elif args.command == "schedule":
        if args.interval_seconds < 3600:
            p.error("scheduled invocation interval must be at least an hour")
        root = Path(args.root).expanduser().resolve()
        value = dict(
            Label="local.ashare-data.daily-update",
            ProgramArguments=[
                sys.executable,
                "-B",
                "-m",
                "ashare_data.cli",
                "daily-update",
                "run",
                "--root",
                str(root),
                "--due",
            ],
            StartInterval=args.interval_seconds,
            RunAtLoad=False,
            StandardOutPath=str(root / "scheduler.log"),
            StandardErrorPath=str(root / "scheduler-error.log"),
        )
        print(plistlib.dumps(value).decode())
    elif args.command == "candidate":
        from ashare_data.storage.increment_release import build_candidate

        print(json.dumps(build_candidate(args.root, args.date, args.output), ensure_ascii=False))
    elif args.command == "publish":
        from ashare_data.storage.increment_release import publish_increment

        result = publish_increment(
            args.root,
            days=args.dates,
            release_root=args.release_root,
            compact_staging_metadata=not args.no_compact_staging_metadata,
            if_mounted=args.if_mounted,
        )
        print(json.dumps(result, ensure_ascii=False))
    elif args.command == "configure":
        updates = {}
        if args.sdk_path:
            updates["sdk_path"] = str(Path(args.sdk_path).expanduser().resolve())
        if args.seed_directory is not None:
            updates["seed_directory"] = str(Path(args.seed_directory).expanduser().resolve())
        if args.release_root:
            updates["base_release"] = {
                "root": str(Path(args.release_root).expanduser().resolve()),
                "mode": "current",
            }
        if args.cmes_raw_root is not None:
            updates["cmes_raw_root"] = (
                str(Path(args.cmes_raw_root).expanduser().resolve())
                if args.cmes_raw_root
                else None
            )
        if args.retry_window_days is not None:
            if not 1 <= args.retry_window_days <= 366:
                p.error("invalid retry-window-days")
            updates["retry_window_days"] = args.retry_window_days
        if args.budget_gib is not None:
            if args.budget_gib <= 0:
                p.error("invalid budget-gib")
            updates["budget_bytes"] = int(args.budget_gib * 1024**3)
        if args.reserve_gib is not None:
            if args.reserve_gib < 0:
                p.error("invalid reserve-gib")
            updates["free_reserve_bytes"] = int(args.reserve_gib * 1024**3)
        if args.ready_time is not None:
            datetime.strptime(args.ready_time, "%H:%M")
            updates["ready_time"] = args.ready_time
        if args.benchmarks is not None:
            updates["benchmark_securities"] = list(dict.fromkeys(args.benchmarks))
        updated = rebind_config(args.root, updates)
        print(
            json.dumps(
                {"root": str(Path(args.root).expanduser().resolve()), "config": updated},
                ensure_ascii=False,
            )
        )
    else:
        return _recorded_run(args)
    return 0


def _recorded_run(args):
    from ashare_data.storage.market_release import atomic_write, canonical

    receipt = {"actual_run_at": datetime.now(timezone.utc).isoformat(), "status": "running"}
    if args.run_report:
        atomic_write(args.run_report, canonical(receipt))
    try:
        code = _run(args, receipt)
        receipt["status"] = ("interrupted" if code == 130 else "failed" if code
                             else "deferred" if receipt.get("deferred") else "succeeded")
        return code
    except BaseException as error:
        receipt.update(status="failed", error_code=getattr(error, "code", type(error).__name__))
        raise
    finally:
        if args.run_report:
            receipt["completed_at"] = datetime.now(timezone.utc).isoformat()
            atomic_write(args.run_report, canonical(receipt))


def _run(args, receipt):
    from ashare_data.market.daily_increment import run, supplement_cmes_raw
    from ashare_data.storage.increment_release import publish_increment

    days = [args.date]
    capture_day = None
    benchmark_only = []
    if args.due:
        from ashare_data.market.increment_schedule import due_plan

        store = IncrementStore(args.root)
        try:
            with store.writer():
                plan = due_plan(store)
                recoverable_days = [
                    r[0]
                    for r in store.db.execute(
                        "SELECT DISTINCT day FROM coverage WHERE kind IN ('daily','minute') "
                        "AND state IN ('partial','window_expired','empty_unknown','source_unavailable','not_yet_available','quality_gap') "
                        "ORDER BY day"
                    )
                ]
                if recoverable_days and store.config.get("cmes_raw_root"):
                    supplement_cmes_raw(store, recoverable_days)
            print(json.dumps({"event": "bounded_catchup_plan", **plan}), flush=True)
            days = plan["days"]
            if args.phase == "benchmark":
                days = plan["benchmark_days"]
            elif args.phase in {"all", "prepare"}:
                benchmark_only = sorted(set(plan["benchmark_days"]) - set(days))
            capture_day = plan["latest_ready_day"]
        finally:
            store.close()
    receipt["planned_days"] = sorted(set(days) | set(benchmark_only))
    for day in benchmark_only:
        result = run(
            args.root, day, phase="benchmark", capture_day=capture_day,
            retry_sources=args.retry_sources,
        )
        if result["stopped"]:
            return 130
    if len(days) > 1 and args.phase == "all":
        # Prepare daily/factor scopes across all gap days first, then evaluate the
        # rolling Sina 1m window once from the newest day across all pending gap days.
        for day in days:
            result = run(
                args.root,
                day,
                phase="prepare",
                retry_sources=args.retry_sources,
                capture_day=capture_day,
            )
            if result["stopped"]:
                return 130
        newest = days[-1]
        older = days[:-1]
        result = run(
            args.root,
            newest,
            phase="minute",
            max_minute_jobs=args.max_minute_jobs,
            retry_sources=args.retry_sources,
            capture_day=capture_day,
            also_minute_days=older,
        )
        if result["stopped"]:
            return 130
        if result.get("minute_sources_blocked"):
            receipt["error_code"] = "MINUTE_SOURCES_BLOCKED"
        for day in older:
            if receipt.get("error_code"):
                break
            result = run(
                args.root,
                day,
                phase="minute",
                max_minute_jobs=args.max_minute_jobs,
                retry_sources=args.retry_sources,
                capture_day=capture_day,
            )
            if result["stopped"]:
                return 130
            if result.get("minute_sources_blocked"):
                receipt["error_code"] = "MINUTE_SOURCES_BLOCKED"
    else:
        for day in days:
            result = run(
                args.root,
                day,
                phase=args.phase,
                max_minute_jobs=args.max_minute_jobs,
                retry_sources=args.retry_sources,
                capture_day=capture_day,
            )
            if result["stopped"]:
                return 130
            if result.get("minute_sources_blocked"):
                receipt["error_code"] = "MINUTE_SOURCES_BLOCKED"
                break
    if args.publish or args.publish_if_mounted:
        pub = publish_increment(
            args.root,
            release_root=args.release_root,
            if_mounted=args.publish_if_mounted,
        )
        receipt.update({k: pub[k] for k in ("release_id", "manifest_sha256", "published_days", "deferred") if k in pub})
        print(json.dumps({"event": "increment_publish", **pub}, ensure_ascii=False), flush=True)
    return 1 if receipt.get("error_code") else 0
