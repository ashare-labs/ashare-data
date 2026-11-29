"""Collect daily reference changes and publish queryable immutable observations."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
import fcntl
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from ashare_data.financials import expansion as e
from ashare_data.providers.daily_sources import IncrementHTTP, SourceUnavailable
from ashare_data.providers.free_updates.free_update_budget import financial_fetcher
from ashare_data.providers.scheduled_facts import (
    FAMILIES, bao_rows, capture_scope, collect_bao_distributions, load_bao_for_day, prepare_sina,
    select_notices, sina_observations,
)
from ashare_data.storage.market_release import MarketRelease
from ashare_data.storage.scheduled_facts import exact_day, publish

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _open_day(updater, day):
    # Only suppress daily market-source alerts when the scheduler confirmed a closure.
    import sqlite3
    path = Path(updater).resolve() / "control.sqlite3"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT is_open FROM calendar WHERE day=?", (day,)).fetchone()
    return bool(row[0]) if row else None


def run(release_root, updater_root, stage, day, *, shards=30, securities=(), interval=2,
        lookback_days=550, notice_window=3, fetcher=None, disclosure_http=None, max_jobs=0, dividend_collector=None):
    day = exact_day(day)
    today = datetime.now(SHANGHAI).date().isoformat()
    if day > today:
        raise ValueError("Cannot collect a future day")
    if not 1 <= shards <= 366 or interval < 2 or not 1 <= notice_window <= 14 or lookback_days < notice_window:
        raise ValueError("Invalid source scope or rate")
    stage, release_root = Path(stage).resolve(), Path(release_root).resolve()
    if stage == release_root or stage.is_relative_to(release_root):
        raise ValueError("Keep retained provider receipts outside the formal release root")
    batch = stage / day
    batch.mkdir(parents=True, exist_ok=True)
    with (stage / "scheduled-facts.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _run(release_root, updater_root, stage, batch, day, shards, securities,
                    interval, lookback_days, notice_window, fetcher, disclosure_http, max_jobs, dividend_collector)


def _run(release_root, updater_root, stage, batch, day, shards, securities,
         interval, lookback_days, notice_window, fetcher, disclosure_http, max_jobs, dividend_collector):
    release = MarketRelease(release_root)
    scope = {s: list(FAMILIES) for s in capture_scope(release, day, shards, securities)}
    expected = _open_day(updater_root, day)
    history = batch / "capture-plan.json"
    if history.is_file():
        saved = json.loads(history.read_bytes())
        scope, notices, discovery = saved["scope"], saved["notices"], saved["discovery"]
    else:
        notices, discovery = [], dict(state="test_explicit_scope" if securities else "not_visited")
        if not securities:
            try:
                http = disclosure_http or IncrementHTTP(stage / "disclosures", stage, interval=interval)
                first = (date.fromisoformat(day) - timedelta(days=notice_window-1)).isoformat()
                recent, notices, summary = select_notices(http, first, day, release)
                for s, families in recent.items():
                    scope.setdefault(s, families)
                discovery = dict(state="observed", **summary)
            except (SourceUnavailable, OSError, KeyError, ValueError, TypeError) as exc:
                discovery = dict(state="error", reason=str(exc))
        # Resume the exact same receipts after interruption. Revisit the public index
        # again on the next turn if it failed this time.
        if discovery["state"] != "error":
            e.immutable(history, e.encoded(dict(scope=scope, notices=notices, discovery=discovery)))
    capture = batch / "sina"
    # When discovery failed do not freeze an incomplete scope over the valid receipts.
    # Retry discovery first; scheduled reconciliation alone is not a current-day success.
    gaps = []
    if scope and discovery["state"] != "error":
        prepare_sina(capture, day, sorted(scope), lookback_days=lookback_days, families_by_security=scope)
        kwargs = dict(fetcher=fetcher or financial_fetcher(e), adaptive=True, max_jobs=max_jobs)
        # Preserve provider cooldown/denials across dated folders. The lock enclosing
        # this run serializes access to the one shared source-state file.
        common_state, local_state = stage / "sina-source-state.json", capture / "source-state.json"
        if common_state.is_file():
            e.atomic(local_state, common_state.read_bytes())
        try:
            # Existing worker emits per-request diagnostics. The CLI reserves stdout
            # for the single machine-readable result below.
            import contextlib
            import sys
            with contextlib.redirect_stdout(sys.stderr):
                e.run(capture, interval=interval, **kwargs)
        finally:
            if local_state.is_file():
                e.atomic(common_state, local_state.read_bytes())
        records, gaps = sina_observations(capture, day)
    else:
        records = []
    bao, pending = bao_rows(day, load_bao_for_day(updater_root, day), release.identifiers)
    if expected is not False:
        gaps.extend(pending)
    dividend_symbols = {x["security"] for x in bao if x["kind"] == "factor"}
    dividend_symbols.update(x["security"] for x in notices
                            if "sina_actions" in json.loads(x["body"])["requested_families"]
                            and not x["security"].startswith("BJ."))
    collect = dividend_collector or collect_bao_distributions
    distributions, dividend_gaps = collect(updater_root, batch, day, dividend_symbols)
    gaps.extend(dividend_gaps)
    records.extend(bao)
    records.extend(distributions)
    records.extend(notices)
    result = {
        "date": day,
        "known_trade_day": expected,
        "disclosure_discovery": discovery,
        "sina_issuers_requested": len(scope),
        "pending": dict(Counter(x["state"] for x in gaps)),
        "gaps": gaps,
        "offerings": dict(Counter(x["kind"] for x in records)),
        "published": publish(release_root, records),
    }
    e.atomic(batch / "result.json", e.encoded(result))
    return result


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    runner = sub.add_parser("run")
    for name in ("release-root", "updater-root", "stage"):
        runner.add_argument("--" + name, required=True)
    runner.add_argument("--date", default=datetime.now(SHANGHAI).date().isoformat())
    runner.add_argument("--shards", type=int, default=30, help="reconciliation rotation (changes always run urgently)")
    runner.add_argument("--security", action="append", default=[], help="explicit development/targeted scope")
    runner.add_argument("--interval", type=float, default=2)
    runner.add_argument("--lookback-days", type=int, default=550)
    runner.add_argument("--notice-window", type=int, default=3)
    runner.add_argument("--max-jobs", type=int, default=0)
    reader = sub.add_parser("query")
    reader.add_argument("--release-root", required=True)
    reader.add_argument("--release-id", type=int)
    reader.add_argument("--security", required=True)
    reader.add_argument("--as-of", required=True, help="Offset-aware cutoff")
    reader.add_argument("--kind", required=True, choices=["filing", "distribution", "security_status", "security_lifetime", "factor", "coverage"])
    reader.add_argument("--date", required=True, help="Session, period, or first action day")
    reader.add_argument("--end")
    reader.add_argument("--statement", choices=["fzb", "lrb", "llb"])
    args = p.parse_args(argv)
    if args.command == "run":
        result = run(args.release_root, args.updater_root, args.stage, args.date,
                     shards=args.shards, securities=args.security, interval=args.interval,
                     lookback_days=args.lookback_days, notice_window=args.notice_window, max_jobs=args.max_jobs)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        # The records actually obtained are still published even if other sources failed.
        return 1 if result["pending"] or result["disclosure_discovery"]["state"] == "error" else 0
    frozen = MarketRelease(args.release_root, args.release_id)
    api = frozen.scheduled_facts()
    security, day, cutoff = args.security, args.date, args.as_of
    if args.kind == "filing":
        if not args.statement:
            p.error("filing requires --statement fzb/lrb/llb")
        rows = api.financial_versions(security, args.statement, day, as_of=cutoff)
    elif args.kind == "distribution":
        rows = api.distribution_events(security, start=day, end=args.end or day, as_of=cutoff)
    else:
        endpoint = {"security_status": api.security_status, "security_lifetime": api.security_lifetime,
                    "factor": api.factor_event, "coverage": api.coverage}[args.kind]
        rows = endpoint(security, day, as_of=cutoff)
    print(json.dumps(dict(data=rows, release=frozen.receipt()), ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
