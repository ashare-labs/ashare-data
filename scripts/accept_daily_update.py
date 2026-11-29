"""Bounded raw-to-normalized key/value reconciliation for one collected market day.

Reads only the selected updater root, requires its writer lock and performs no network requests.
The report is small; raw captures and candidate files are not copied.
"""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import re
import time
from functools import lru_cache
from urllib.parse import parse_qs, urlsplit

from ashare_data.market.increment import normalize_values, sohu_capture
from ashare_data.providers.cmes import native_security
from ashare_data.providers import eastmoney_minute
from ashare_data.providers.daily_sources import assess_minutes, equity_security
from ashare_data.storage.daily_increment import IncrementStore
from ashare_data.storage.increment_release import _select_day_rows, _series_for
from ashare_data.storage.market_release import FIELDS, MarketRelease, atomic_write, canonical, connection


def values(row):
    from decimal import Decimal
    return tuple(None if row.get(k) is None else Decimal(str(row[k])) for k in FIELDS)


def verify_candidate(store, day, release):
    """Compare persisted candidate keys and exact values to normalized observations."""
    securities = dict(store.db.execute("SELECT instrument_id,security FROM instruments"))
    checked = 0
    observed = set()
    with closing(connection(memory="512MB", threads=1)) as db:
        for item in release.files:
            if item["series_id"] not in (1, 6, 7, eastmoney_minute.SERIES) or not item["first_date"] <= day <= item["last_date"]:
                continue
            if day < item.get("scope_start", item["first_date"]) or day > item.get("scope_end", item["last_date"]):
                continue
            frequency = "1d" if item["table"] == "bars_1d" else "1m"
            security = securities.get(item["instrument_id"])
            if not security:
                continue
            original = store.db.execute("SELECT * FROM observations WHERE trade_date=? AND security=? AND frequency=?",
                                        (day, security, frequency)).fetchall()
            if not original and item["series_id"] in (1, 7):
                continue
            def key(row):
                label = row["label_at"]
                label = datetime.fromisoformat(label).astimezone(timezone.utc) if label else None
                return row["source"], label, values(dict(row))
            expected = {key(r) for r in original if _series_for(frequency, r["source"]) == item["series_id"]}
            sources = "('baostock','sohu','sina','cmes','eastmoney_trends','tencent')" if any(
                r["source"] == "cmes" for r in original
            ) else "('baostock','sohu','sina','eastmoney_trends','tencent')"
            rows = db.execute("SELECT source,label_at," + ",".join(FIELDS) +
                              " FROM read_parquet(?) WHERE instrument_id=? AND series_id=? AND trade_date=? AND source IN " + sources,
                              [str(release.verify(item)), item["instrument_id"], item["series_id"], day]).fetchall()
            actual = {(r[0], r[1], tuple(r[2:])) for r in rows}
            assert len(actual) == len(rows), (security, "duplicate candidate keys/values")
            assert expected == actual, (security, frequency, "candidate key/value differs")
            checked += len(actual)
            observed.add((security, frequency, item["series_id"]))
    priority = {source: n for n, source in enumerate(["cmes", *store.config["daily_sources"]])}
    groups = store.db.execute("SELECT DISTINCT security,frequency FROM observations WHERE trade_date=?", (day,)).fetchall()
    for security, frequency in groups:
        raw = store.db.execute("SELECT * FROM observations WHERE trade_date=? AND security=? AND frequency=?",
                               (day, security, frequency)).fetchall()
        chosen = _select_day_rows(raw, frequency, priority, Counter())
        if chosen:
            series = _series_for(frequency, chosen[0]["source"])
            assert (security, frequency, series) in observed, "candidate missing selected observations"
    return checked


def verify(root, day, candidate=None):
    started = time.monotonic()
    store = IncrementStore(root)
    counts, dispositions, patterns = Counter(), Counter(), Counter()
    missing_assets = []
    try:
        with store.writer():
            store.register_request_cache(day)
            @lru_cache(maxsize=2)
            def capture(asset):
                receipt_row = store.db.execute("SELECT body FROM captures WHERE sha256=?", (asset,)).fetchone()
                if receipt_row is None:
                    return None
                receipt = json.loads(receipt_row[0])
                path = Path(receipt.get("path", receipt.get("capture_path", "")))
                raw = gzip.decompress(path.read_bytes())
                assert hashlib.sha256(raw).hexdigest() == asset, "raw capture changed"
                contexts = [json.loads(r[0]) for r in store.db.execute("SELECT body FROM capture_requests WHERE asset_id=?", (asset,))]
                return receipt, raw, contexts
            def minute_raw(source, security, raw, contexts, body):
                if source == eastmoney_minute.SOURCE:
                    market, code = eastmoney_minute.symbol(security)
                    assert any(parse_qs(urlsplit(r.get("url", "")).query).get("secid") == [f"{market}.{code}"]
                               for r in contexts), "Eastmoney minute request identity missing"
                    return eastmoney_minute.assess(raw, security, day)
                symbol = native_security(security).replace(".", "").lower()
                assert any(parse_qs(urlsplit(r.get("url", "")).query).get("symbol") == [symbol]
                           for r in contexts), "minute request identity missing"
                return assess_minutes(raw, day, store.config["minute_window"], trade_status=body.get("trade_status"))
            @lru_cache(maxsize=2)
            def bao_rows(asset):
                return json.loads(capture(asset)[1])["rows"]
            verified_minute_keys = set()
            coverage = store.db.execute("SELECT * FROM coverage WHERE day=? AND kind IN ('daily','minute','benchmark') ORDER BY kind,security", (day,)).fetchall()
            for number, entry in enumerate(coverage, 1):
                body = json.loads(entry["body"])
                asset = body.get("source_asset_id")
                frequency = "1m" if entry["kind"] == "minute" else "1d"
                if not asset:
                    counts["unavailable_or_no_capture"] += 1
                    continue
                retained = capture(asset)
                if retained is None:
                    missing_assets.append([entry["security"], asset])
                    continue
                receipt, raw, contexts = retained
                counts["verified_captures"] += 1
                if frequency == "1m":
                    source = body.get("source", "sina")
                    parsed, summary = minute_raw(source, entry["security"], raw, contexts, body)
                    for key in ("input_rows", "adopted", "equal_duplicate", "resolved_unused", "quarantined", "format_rejected"):
                        dispositions[key] += summary[key]
                        assert summary[key] == body[key], (entry["security"], key, "input accounting differs")
                    expected = {(str(r["label_at"]), values(r)) for r in parsed if r["disposition"] == "adopted"}
                    patterns[json.dumps(dict(observed=summary["observed_count"], missing=summary["missing_regular_labels"],
                                             only_closing_auction=summary["missing_labels"] == [day + " 14:58:00", day + " 14:59:00"]), sort_keys=True)] += 1
                elif body.get("source") == "sohu":
                    symbol = native_security(entry["security"]).replace(".", "").lower()
                    if body.get("reason") == "omitted from batch":
                        match = re.fullmatch(r"\s*historySearchHandler\((.*)\);?\s*", raw.decode("gb18030"), re.S)
                        assert match, "invalid retained Sohu envelope"
                        blocks = json.loads(match[1])
                        blocks = blocks if isinstance(blocks, list) else [blocks]
                        code = "cn_" + symbol[2:]
                        assert all(b.get("code") != code for b in blocks), "reported omission has source data"
                        assert any(code in parse_qs(urlsplit(r.get("url", "")).query).get("code", [""])[0].split(",")
                                   for r in contexts), "Sohu omitted-security request identity missing"
                        parsed, native = [], []
                        counts["sohu_confirmed_omitted_security_days"] += 1
                    else:
                        parsed, native = sohu_capture(raw, receipt, symbol, day, day, source_block=body["source_block"])
                    expected = {("", values(normalize_values({k: str(r[k]) if r.get(k) is not None else None
                                                             for k in ("open", "high", "low", "close", "volume", "amount")}))) for r in parsed}
                    source = "sohu"
                    counts["daily_native_rows"] += len(native)
                elif entry["kind"] == "benchmark" and body.get("source") == "tencent":
                    from ashare_data.market.benchmarks import BENCHMARKS
                    symbol = BENCHMARKS[entry["security"]][1]
                    assert any(params and params[0].split(",")[:4] == [symbol, "day", day, day]
                               for params in (parse_qs(urlsplit(r.get("url", "")).query).get("param")
                                              for r in contexts)), "benchmark request identity missing"
                    native = json.loads(raw)["data"][symbol].get("day", [])
                    parsed = [r for r in native if r[0] == day]
                    assert len(parsed) <= 1
                    expected = {("", values(normalize_values(dict(zip(
                        ("open", "close", "high", "low"), r[1:5], strict=True,
                    ))))) for r in parsed}
                    source = "tencent"
                elif body.get("source") == "baostock":
                    parsed = [r for r in bao_rows(asset) if equity_security(r.get("code")) == entry["security"] and r.get("date") == day]
                    expected = {("", values(normalize_values(r))) for r in parsed}
                    source = "baostock"
                    counts["daily_native_rows"] += len(parsed)
                else:
                    counts["unsupported_verifier_source"] += 1
                    continue
                actual = {(r["label_at"], values(dict(r))) for r in store.db.execute(
                    "SELECT * FROM observations WHERE source=? AND frequency=? AND security=? AND trade_date=?",
                    (source, frequency, entry["security"], day))}
                assert expected <= actual, (entry["security"], "raw key/value missing or differs")
                if frequency == "1m":
                    verified_minute_keys.update((source, entry["security"], label, value) for label, value in expected)
                counts["verified_key_values"] += len(expected)
                counts["retained_other_versions"] += len(actual - expected)
                evidence = body.get("trading_status_evidence")
                if evidence:
                    native_status = bao_rows(evidence["source_asset_id"])[evidence["source_row"]]
                    assert (equity_security(native_status["code"]), native_status["date"], native_status["tradestatus"]) == (
                        entry["security"], day, evidence["tradestatus"]), "trading status evidence differs"
                    counts["verified_trading_statuses"] += 1
                    counts["source_declared_suspensions"] += int(evidence["tradestatus"] == "0")
                if number % 500 == 0:
                    print(json.dumps(dict(event="raw_reconciliation", completed=number, total=len(coverage))), flush=True)
            assert not missing_assets, "referenced raw captures missing"
            assert dispositions["input_rows"] == sum(dispositions[k] for k in ("adopted", "equal_duplicate", "resolved_unused", "quarantined", "format_rejected"))
            duplicate_keys = store.db.execute("SELECT count(*) FROM (SELECT source,frequency,security,trade_date,label_at,row_hash,count(*) n "
                                              "FROM observations WHERE trade_date=? GROUP BY 1,2,3,4,5,6 HAVING n>1)", (day,)).fetchone()[0]
            assert duplicate_keys == 0
            total = store.db.execute("SELECT count(*) FROM observations WHERE trade_date=?", (day,)).fetchone()[0]
            # Independently reconcile staged minute versions, including a prior
            # partial source preserved when coverage now points at the backup.
            by_asset = {}
            for row in store.db.execute("SELECT * FROM observations WHERE trade_date=? AND frequency='1m'", (day,)):
                by_asset.setdefault((row["source"], row["security"], row["asset_id"]), []).append(row)
            previous_verified = 0
            for (source, security, asset), staged in by_asset.items():
                if source not in {"sina", eastmoney_minute.SOURCE}:
                    continue
                _, raw, contexts = capture(asset)
                parsed, _ = minute_raw(source, security, raw, contexts, {})
                actual = {r["source_row"]: r for r in parsed if r["disposition"] == "adopted"}
                for row in staged:
                    value = actual[row["source_row"]]
                    assert (str(value["label_at"]), values(value)) == (
                        row["label_at"], values(dict(row))), "raw key/value missing or differs"
                previous_verified += sum(
                    (source, security, row["label_at"], values(dict(row))) not in verified_minute_keys
                    for row in staged
                )
            if counts["retained_other_versions"] > previous_verified:
                raise AssertionError("additional versions require explicit raw reconciliation")
            assert counts["verified_key_values"] + previous_verified == total, "normalized rows missing from raw reconciliation"
            for (body,) in store.db.execute("SELECT body FROM factors WHERE day=?", (day,)):
                record = json.loads(body)
                assert bao_rows(record["source_asset_id"])[record["source_row"]] == record["native"], "native factor differs"
                counts["verified_native_factors"] += 1
            for rejection in store.db.execute("SELECT * FROM rejections WHERE day=?", (day,)):
                _, raw, _ = capture(rejection["asset_id"])
                envelope = json.loads(raw)
                if isinstance(envelope, dict) and isinstance(envelope.get("data"), dict) and "trends" in envelope["data"]:
                    rows = envelope["data"]["trends"]
                else:
                    rows = envelope["rows"] if isinstance(envelope, dict) else envelope
                assert rows[rejection["source_row"]] == json.loads(rejection["native"]), "quarantined original differs"
                counts["verified_quarantined_originals"] += 1
            result = dict(day=day, counts=dict(counts), minute_raw_dispositions=dict(dispositions),
                          minute_label_patterns=[dict(json.loads(k), securities=v) for k, v in patterns.items()],
                          duplicate_key_value_rows=duplicate_keys, coverage=store.report(day),
                          elapsed_seconds=time.monotonic() - started, task_bytes=store.budget())
            bao_accounting = store.root / "runs" / day / "baostock-accounting.json"
            if bao_accounting.exists():
                result["baostock_raw_dispositions"] = json.loads(bao_accounting.read_bytes())
                for value in result["baostock_raw_dispositions"].values():
                    assert value["input_rows"] == sum(value[k] for k in ("adopted", "equal_duplicate", "resolved_unused", "quarantined", "format_rejected"))
            if candidate:
                release = MarketRelease(candidate)
                result["candidate"] = dict(release.receipt(), files=len(release.files),
                                           rows=sum(f["rows"] for f in release.files),
                                           mismatches=sum(f["key_value_mismatches"] for f in release.files))
                assert result["candidate"]["mismatches"] == 0
                result["candidate"]["verified_normalized_key_values"] = verify_candidate(store, day, release)
            result["elapsed_seconds"] = time.monotonic() - started
            return result
    finally:
        store.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", required=True)
    p.add_argument("--date", required=True)
    p.add_argument("--candidate")
    args = p.parse_args()
    result = verify(args.root, args.date, args.candidate)
    path = Path(args.root) / "evidence" / ("acceptance-" + args.date + ".json")
    atomic_write(path, canonical(result))
    print(json.dumps(dict(report=str(path), **result), ensure_ascii=False))
