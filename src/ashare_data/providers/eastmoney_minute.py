"""Fallback capture for native, unadjusted Eastmoney A-share minute trends."""

from datetime import datetime
from decimal import Decimal
import json
from urllib.parse import urlencode

from ashare_data.providers.cmes import native_security
from ashare_data.providers.daily_sources import assess_minutes, session_labels

SOURCE = "eastmoney_trends"
SERIES = 12  # CMES owns 8..11 for its 5/15/30/60-minute bars.
WINDOW = 5
URL = "https://push2his.eastmoney.com/api/qt/stock/trends2/get?"


def symbol(security):
    venue, code = native_security(security).split(".")
    return {"SH": 1, "SZ": 0, "BJ": 0}[venue], code


def fetch(http, security):
    market, code = symbol(security)
    body, receipts = http.get(
        URL + urlencode(dict(
            fields1="f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13",
            fields2="f51,f52,f53,f54,f55,f56,f57,f58",
            ut="7eea3edcaed734bea9cbfc24409ed989", ndays=WINDOW, iscr=0,
            secid=f"{market}.{code}",
        )),
        "https://quote.eastmoney.com/",
    )
    return body, receipts[-1]


def assess(body, security, day):
    """Keep only valid regular native OHLC; historic zero opens are rejected, not inferred."""
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get("rc") != 0:
        raise ValueError("Eastmoney minute response failed")
    data = payload.get("data")
    market, code = symbol(security)
    if not isinstance(data, dict) or (data.get("market"), data.get("code")) != (market, code):
        raise ValueError("Eastmoney minute instrument mismatch or empty payload")
    raw = data.get("trends")
    if not isinstance(raw, list) or data.get("trendsTotal") != len(raw) or len(raw) > WINDOW * 241:
        raise ValueError("inconsistent Eastmoney minute row count")
    converted, locators, opening_snapshots = [], [], []
    for i, value in enumerate(raw):
        label, opening, close, high, low, volume, amount, _ = value.split(",")
        if datetime.strptime(label, "%Y-%m-%d %H:%M").isoformat(" ", timespec="minutes") != label:
            raise ValueError("invalid Eastmoney minute label")
        if label.endswith(" 09:30"):
            opening_snapshots.append(dict(source_row=i, native=value, native_label=label + ":00",
                                          disposition="resolved_unused", reason="opening_snapshot"))
            continue
        locators.append(i)
        converted.append(dict(
            day=label + ":00", open=opening, close=close, high=high, low=low,
            volume=str(Decimal(volume) * 100), amount=amount,
        ))
    rows, coverage = assess_minutes(json.dumps(converted).encode(), day, WINDOW * 241)
    regular = session_labels(day)
    for row in rows:
        row["source_row"] = locators[row["source_row"]]
        row["native"] = raw[row["source_row"]]
        if row["disposition"] == "adopted" and row["native_label"] not in regular:
            # The upstream 09:30 observation is an opening snapshot, not the 09:31 bar.
            row.update(disposition="resolved_unused", reason="outside_regular_minute_labels")
            coverage["observed_count"] -= 1
            coverage["adopted"] -= 1
            coverage["resolved_unused"] += 1
    rows.extend(opening_snapshots)
    rows.sort(key=lambda r: r["source_row"])
    coverage["input_rows"] = coverage["returned_rows"] = len(raw)
    coverage["resolved_unused"] += len(opening_snapshots)
    coverage["extra_labels"] = [label for label in coverage["extra_labels"] if label in regular]
    coverage.update(
        source=SOURCE, unit_contract="native OHLC; volume lots*100; amount CNY",
        interval_semantics="native Asia/Shanghai minute labels; no source stitching",
    )
    return rows, coverage
