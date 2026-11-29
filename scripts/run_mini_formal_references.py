"""Keep the existing native macro and block-trade writers independent of daily bars.

Run with the existing ops interpreter. Uses the ordinary release writer and the
same staging lock as the legacy combined job; does not collect or publish bars.
"""
import argparse
import fcntl
import json
from datetime import datetime, timedelta
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

PROBES = ("600900.XSHG", "000001.XSHE")
MACRO_ROWS = [155, 156, 157, 161, 162, 170, 171, 172, 174, 176, 184, 185]


def reader(url, root, as_of):
    def read(start, end):
        req = Request(url, json.dumps(dict(securities=PROBES, start=start, end=end)).encode(),
                      {"Content-Type": "application/json"})
        with urlopen(req, timeout=90) as response:
            product = json.load(response)
        pointer = product["market_release"]
        if Path(pointer["root"]).resolve() != root or product["price_basis"] != "raw":
            raise RuntimeError("Existing reference writer expected the production raw market release")
        return product

    present = read((as_of - timedelta(days=12)).isoformat(), as_of.isoformat())
    day = min(max(r["date"] for r in present["rows"] if r["security"] == code) for code in PROBES)

    def official():
        product = read(day, day)
        if not set(PROBES) <= {r["security"] for r in product["rows"] if r["date"] == day}:
            raise RuntimeError("Production price probes missing at reference publication")
        return product["market_release"]

    return day, official


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--market-root", type=Path, required=True)
    p.add_argument("--staging", type=Path, required=True)
    p.add_argument("--production-prices", required=True)
    p.add_argument("--macro-recurring", type=Path, required=True)
    p.add_argument("--block-trade-source", type=Path, required=True)
    p.add_argument("--check", action="store_true", help="Probe the live owner without publishing")
    args = p.parse_args(argv)
    root, stage = args.market_root.resolve(), args.staging.resolve()
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    day, official = reader(args.production_prices, root, now.date())
    if args.check:
        formal = official()
        print(json.dumps({"reference_price_day": day, "release_id": formal["release_id"]}))
        return 0
    from ashare_data.storage.block_trades import run_owner
    from ashare_data.storage.scheduled_macro import run_prior_cohort

    errors = {}
    if (stage / "pause-before-publication").exists():
        print('{"state":"paused"}')
        return 0
    with (stage / "job.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('{"state":"deferred","reason":"legacy job lock held"}')
            return 1
        for key, action in (
            ("macro", lambda: run_prior_cohort(root, stage, args.macro_recurring, MACRO_ROWS,
                                               local_day=now.date().isoformat(), read_market=official, job_lock=lock)),
            ("blocks", lambda: run_owner(root, stage, args.block_trade_source,
                                         local_day=now.date().isoformat(), read_market=official, job_lock=lock)),
        ):
            try:
                print(json.dumps({key: action()}, ensure_ascii=False), flush=True)
            except Exception as exc:
                errors[key] = str(exc)
    if errors:
        print(json.dumps({"errors": errors}, ensure_ascii=False), flush=True)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
