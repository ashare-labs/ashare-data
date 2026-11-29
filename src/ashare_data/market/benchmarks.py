"""Collect selected raw index closes via the same MarketRelease as stock bars."""

from datetime import date
from pathlib import Path

from ashare_data.market.increment import normalize_values
from ashare_data.providers.daily_sources import SourceUnavailable, tencent_daily
from ashare_data.storage.daily_increment import COMPLETE_COVERAGE, resolve_base_release


# Explicit identities: an unqualified 000001 may otherwise select Ping An Bank.
BENCHMARKS = {
    "000300.XSHG": ("沪深300", "sh000300"),
    "000905.XSHG": ("中证500", "sh000905"),
    "000016.XSHG": ("上证50", "sh000016"),
    "000001.XSHG": ("上证指数", "sh000001"),
    "000852.XSHG": ("中证1000", "sh000852"),
    "399001.XSHE": ("深证成指", "sz399001"),
    "399006.XSHE": ("创业板指", "sz399006"),
}
DEFAULT_BENCHMARKS = ("000300.XSHG", "000905.XSHG")


def missing_jobs(store, day, observed=None, *, ids=None):
    """The resumable collector must not mistake a staged success for a production row."""
    if ids is None:
        ids = dict(store.db.execute("SELECT security,instrument_id FROM instruments"))
    missing = []
    for security in store.config.get("benchmark_securities", ()):
        if observed is not None and (ids.get(security), day) in observed["bars_1d"]:
            continue
        staged = store.db.execute(
            "SELECT state FROM coverage WHERE day=? AND security=? AND kind='benchmark'",
            (day, security),
        ).fetchone()
        if staged is None or staged[0] not in COMPLETE_COVERAGE:
            missing.append(security)
    return missing


def collect_benchmarks(store, day, http, *, stopped=lambda: False):
    securities = store.config.get("benchmark_securities", ())
    if not securities:
        return
    trade_day = store.db.execute("SELECT is_open FROM calendar WHERE day=?", (day,)).fetchone()
    if trade_day is None or trade_day[0] != 1:
        return
    base = resolve_base_release(store.config.get("base_release"))
    for security in missing_jobs(store, day):
        if stopped():
            break
        name, symbol = BENCHMARKS[security]
        instrument = base.instruments.get(security) if base else None
        if instrument and instrument["asset_class"] != "index":
            raise ValueError(f"Expected an index identity for {security}")
        with store.db:
            store.instrument(
                security, name=name, state="benchmark",
                body={"asset_class": "index", "source_symbol": symbol},
                instrument_id=instrument["instrument_id"] if instrument else None,
            )
            store.db.execute(
                "INSERT OR IGNORE INTO jobs(day,security,kind,state) VALUES(?,?,'benchmark','pending')",
                (day, security),
            )
        store.start(day, security, "benchmark")
        record = dict(source="tencent", observed_count=0)
        if instrument and any(
            r["close_price"] is not None and r["close_price"] > 0
            for series in (1, 5)
            for r in base.read("bars_1d", security, day, day, series_id=series)
        ):
            record.update(state="baseline_covered", source="formal_release")
        else:
            # Refresh a short/empty response on the next scheduled pass. Success
            # remains frozen; the raw payload stays in the ordinary receipt archive.
            http.history.refresh = True
            try:
                bars, receipts = tencent_daily(http, symbol, day, day)
                receipt = receipts[-1]
                with store.db:
                    asset = store.capture(dict(
                        receipt,
                        path=receipt.get("path") or str(Path(http.root) / "raw" / (receipt["sha256"] + ".gz")),
                    ))
                    record["source_asset_id"] = asset
                    if len(bars) != 1 or date.fromisoformat(bars[0]["date"]).isoformat() != day:
                        record.update(state="not_yet_available", reason="no unique index bar on requested date")
                    else:
                        # Index levels are points; equity share volume is not inferred.
                        values = normalize_values(dict(bars[0], volume=None, amount=None))
                        outcome = store.observe(
                            "tencent", "1d", security, day, values, asset, 0, receipt["received_at"]
                        )
                        record.update(
                            state="quality_gap" if outcome["conflict"] else "complete",
                            observed_count=1, **outcome,
                        )
            except (SourceUnavailable, ValueError, OSError, KeyError, TypeError) as error:
                record.update(state="source_unavailable", reason=str(error))
            finally:
                http.history.refresh = False
        with store.db:
            store.cover(day, security, "benchmark", record)
            # A missing benchmark must not block valid stock publication; the
            # separate benchmark due scan will retry uncovered benchmarks.
            store.finish(day, security, "benchmark")
