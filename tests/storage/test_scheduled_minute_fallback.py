from collections import Counter
from contextlib import closing
from datetime import datetime
import gzip
import hashlib
import importlib.util
from pathlib import Path
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from ashare_data.market import daily_increment as collector
from ashare_data.market.increment_schedule import due_plan
from ashare_data.product.market_release import minute_prices
from ashare_data.providers import eastmoney_minute as backup
from ashare_data.providers.daily_sources import SourceBlocked, session_labels
from ashare_data.storage.daily_increment import IncrementStore, initialize
from ashare_data.storage.increment_release import _select_day_rows, publish_increment
from ashare_data.storage.market_release import MarketRelease

from test_daily_increment import config, member, native
from test_daily_increment_release import baseline


DAY = "2024-01-03"
PREVIOUS = "2024-01-02"
SECURITY = "600000.XSHG"


def trends(day, opening=10):
    return [
        f"{label[:16]},{opening},10,11,9,1,1000,10"
        for label in sorted(session_labels(day) | {day + " 09:30:00"})
    ]


def response(rows):
    return json.dumps({"rc": 0, "data": {
        "code": "600000", "market": 1, "trends": rows, "trendsTotal": len(rows),
    }}).encode()


class Captures:
    def __init__(self, root):
        self.root = root
        self.history = SimpleNamespace()
        self.calls = []
        (root / "raw").mkdir(parents=True)

    def receipt(self, body, source):
        sha = hashlib.sha256(body).hexdigest()
        path = self.root / "raw" / (sha + ".gz")
        path.write_bytes(gzip.compress(body))
        return body, dict(
            path=str(path), sha256=sha, received_at="2024-01-03T09:00:00Z",
            url={"sina": "https://quotes.sina.cn/test?symbol=sh600000",
                 backup.SOURCE: "https://push2his.eastmoney.com/api/qt/stock/trends2/get?secid=1.600000"}[source],
        )


def test_native_trends_units_opening_snapshot_and_invalid_older_ohlc_not_invented():
    body = response(trends(PREVIOUS, opening=0) + trends(DAY))
    rows, old = backup.assess(body, SECURITY, PREVIOUS)
    assert old["state"] == "quality_gap" and old["observed_count"] == 0
    assert not [r for r in rows if r["disposition"] == "adopted"]
    rows, current = backup.assess(body, SECURITY, DAY)
    selected = [r for r in rows if r["disposition"] == "adopted"]
    assert current["state"] == "complete" and len(selected) == current["adopted"] == 240
    assert selected[0]["native_label"] == DAY + " 09:31:00"
    assert selected[0]["source_row"] == 242
    assert selected[0]["volume_shares"] == 100 and selected[0]["turnover_cny"] == 1000
    malformed = response(trends(DAY)[1:-1])
    assert backup.assess(malformed, SECURITY, DAY)[1]["state"] == "partial"


def test_coverage_retry_and_whole_day_fallback_reads_from_published_product(tmp_path, monkeypatch):
    initial = baseline(tmp_path)
    market = tmp_path / "base"
    cfg = dict(config(), base_release=dict(root=str(market), mode="current"))
    root = initialize(tmp_path / "increment", cfg)
    http = Captures(root / "captured")
    day_part = json.dumps([native(DAY + " 09:31:00")]).encode()
    old_part = json.dumps([native(PREVIOUS + " 09:31:00")]).encode()
    combined = json.dumps(json.loads(old_part) + json.loads(day_part)).encode()
    with closing(IncrementStore(root)) as store:
        for day in (PREVIOUS, DAY):
            store.plan(day, [member(SECURITY)])
            with store.db:
                store.db.execute("INSERT INTO calendar VALUES(?,1,'test')", (day,))
                store.finish(day, SECURITY, "daily")
                store.finish(day, SECURITY, "factor")
        def primary(http, security, window):
            http.calls.append("sina")
            return http.receipt(combined, "sina")
        monkeypatch.setattr(collector, "fetch_minute", primary)
        store.config["minute_eastmoney_fallback"] = False
        assert collector.collect_minutes(store, DAY, http, lambda: False, also_days=[PREVIOUS]) == 1
        assert http.calls == ["sina"]
    first = publish_increment(root, release_root=market, free_reserve_bytes=0)
    assert first["release_id"] == initial["release_id"] + 1
    def product(release, day, source="canonical"):
        return minute_prices({"market_release": {**release.receipt(), "root": str(market)}}, SECURITY, day + "T09:31:00+08:00", day + "T15:00:00+08:00", release=release, source=source)
    frozen = MarketRelease(market, first["release_id"])
    assert [r["source"] for r in product(frozen, DAY)["rows"]] == ["sina"]

    with closing(IncrementStore(root)) as store:
        plan = due_plan(store, datetime(2024, 1, 3, 21, tzinfo=ZoneInfo("Asia/Shanghai")), fetch_calendar=False)
        assert DAY in plan["days"]
        for day in (PREVIOUS, DAY):
            collector.reopen_minute_gaps(store, day, DAY, retry_sources=True)
        def blocked(http, *args):
            http.calls.append("sina-blocked")
            raise SourceBlocked("fixture: primary unavailable")
        def fallback(http, security):
            http.calls.append(backup.SOURCE)
            return http.receipt(response(trends(PREVIOUS, opening=0) + trends(DAY)), backup.SOURCE)
        monkeypatch.setattr(collector, "fetch_minute", blocked)
        monkeypatch.setattr(backup, "fetch", fallback)
        assert collector.collect_minutes(store, DAY, http, lambda: False, also_days=[PREVIOUS]) == 1
        assert http.calls[-2:] == ["sina-blocked", backup.SOURCE]
        assert store.db.execute("SELECT count(*) FROM captures").fetchone()[0] == 2
        status = store.report(DAY)["kinds"]["minute"]["states"]
        assert status == {"complete": 1}
        assert store.report(PREVIOUS)["kinds"]["minute"]["states"] == {"partial": 1}
        # A known complete scope is not opened again, even with explicit retries.
        collector.reopen_minute_gaps(store, DAY, DAY, retry_sources=True)
        assert store.pending(DAY, "minute") == []
    second = publish_increment(root, release_root=market, free_reserve_bytes=0)
    assert second["release_id"] == first["release_id"] + 1
    latest = MarketRelease(market)
    rows = product(latest, DAY)["rows"]
    assert len(rows) == 240 and {r["source"] for r in rows} == {backup.SOURCE}
    assert [r["source"] for r in product(latest, DAY, "sina")["rows"]] == ["sina"]
    assert product(latest, DAY, "sina")["rows"] == product(frozen, DAY)["rows"]
    assert [r["source"] for r in product(latest, PREVIOUS)["rows"]] == ["sina"]
    assert [r["source"] for r in product(frozen, DAY)["rows"]] == ["sina"]
    recipe = Path(__file__).resolve().parents[2] / "scripts" / "accept_daily_update.py"
    spec = importlib.util.spec_from_file_location("minute_fallback_acceptance", recipe)
    verify = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verify)
    assert verify.verify(root, DAY)["counts"]["verified_key_values"] == 240
    with closing(IncrementStore(root)) as store:
        assert verify.verify_candidate(store, DAY, latest) == 241
    again = publish_increment(root, release_root=market, free_reserve_bytes=0)
    assert again["release_id"] == second["release_id"] and again["unchanged"]


def test_source_selection_does_not_stitch_incomplete_days():
    ts = "2024-01-03T09:31:00+08:00"
    rows = [dict(source=s, trade_date=DAY, label_at=ts) for s in ("sina", backup.SOURCE)]
    assert _select_day_rows(rows, "1m", {}, Counter()) == rows[:1]
    assert _select_day_rows(rows[1:], "1m", {}, Counter()) == rows[1:]


def test_postclose_skips_known_market_holiday(tmp_path, monkeypatch):
    root = initialize(tmp_path / "increment", config())
    with closing(IncrementStore(root)) as store, store.db:
        store.db.execute("INSERT INTO calendar VALUES('2024-01-01',0,'test')")
    def unexpected(*args, **kwargs):
        raise AssertionError("closed date should not fetch any source")
    monkeypatch.setattr(collector, "prepare_close_scope", unexpected)
    assert collector.run(root, "2024-01-01", phase="close")["skipped"] == "market_closed"


def test_postclose_retains_known_symbols_when_live_universe_unavailable(tmp_path, monkeypatch):
    root = initialize(tmp_path / "increment", config())
    with closing(IncrementStore(root)) as store:
        store.plan(PREVIOUS, [member(SECURITY)])
        def unavailable(_):
            raise SourceBlocked("fixture: provider outage")
        monkeypatch.setattr(collector, "universe", unavailable)
        collector.prepare_close_scope(store, DAY, None)
        assert [tuple(r) for r in store.db.execute(
            "SELECT security,expected_state,source FROM scopes WHERE day=?", (DAY,)
        )] == [(SECURITY, "unknown", "prior_membership")]
        assert [j["security"] for j in store.pending(DAY, "minute")] == [SECURITY]
        assert not (store.root / "runs" / DAY / "universe.json").exists()
