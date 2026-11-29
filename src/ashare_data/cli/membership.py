"""Collect, publish and query immutable index/industry membership snapshots."""

import argparse
import json
import sys
from pathlib import Path

from ashare_data.core.model import DataError
from ashare_data.product.membership import ReleasedMembership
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
    args = parser.parse_args(argv)

    def flush():
        return publish(args.release_root, sorted((args.staging / "snapshots").glob("*.json")))

    try:
        failed = False
        if args.command in {"collect", "run"}:
            from ashare_data.providers.free_updates.membership_history import collect

            def config(values):
                return None if values is None else {
                    code: int(meaning) for code, meaning in (pair.split("=", 1) for pair in values)
                }

            industry = config(args.industry_group)
            levels = () if args.no_industry else (
                args.industry_level or (sorted(set(industry.values())) if industry else [1, 2, 3]))
            result = collect(args.staging, benchmarks=config(args.benchmark), industry_levels=levels,
                             industry_groups=industry)
            if args.command == "run":
                result["publication"] = flush()
            failed = bool(result["discovery_errors"]) or any(
                r["status"] != "received" for r in result["captures"])
        elif args.command == "backfill":
            from ashare_data.providers.free_updates.membership_history import stage_historical

            result = {"path": str(stage_historical(args.staging, args.archive))}
        elif args.command == "publish":
            result = flush()
        else:
            read = ReleasedMembership(args.release_root, args.release_id,
                                      manifest_sha256=args.manifest_sha256)
            if args.command == "read":
                result = read.snapshot(args.kind, args.group, date=args.date, as_of=args.as_of)
                failed = result["status"] != "received"
            else:
                result = read.coverage(args.kind, args.group, days=args.days)
        print(json.dumps(result, ensure_ascii=False))
        return 1 if failed else 0
    except (DataError, ValueError, TypeError, KeyError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
