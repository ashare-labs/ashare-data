import json
from contextlib import closing

import pytest

from ashare_data.market import daily_increment as collector
from ashare_data.market.increment import normalize_values
from ashare_data.product.market_release import minute_prices
from ashare_data.providers import eastmoney_minute as backup
from ashare_data.providers.daily_sources import SourceBlocked, session_labels
from ashare_data.storage.daily_increment import IncrementStore, initialize
from ashare_data.storage.increment_release import publish_increment
from ashare_data.storage.market_release import MarketRelease
from ashare_data.storage.offline_market import offline_dropbox
from test_daily_increment import config, member, native
from test_daily_increment_release import baseline
from test_offline_market import BAR_HEADER, _csv
from test_scheduled_minute_fallback import DAY, SECURITY, Captures, response, trends


def test_zero_auction_is_not_a_bad_regular_bar():
    native_rows = trends(DAY)
    native_rows[0] = f"{DAY} 09:30,0,0,0,0,0,0,0"
    rows, coverage = backup.assess(response(native_rows), SECURITY, DAY)
    assert coverage["state"] == "complete"
    assert coverage["adopted"] == 240 and coverage["resolved_unused"] == 1
    assert rows[0]["reason"] == "opening_snapshot" and rows[0]["source_row"] == 0
    assert rows[1]["source_row"] == 1 and rows[-1]["source_row"] == 240
    assert backup.SERIES not in (8, 9, 10, 11)


def test_blocked_minute_sources_leave_pending_work_without_stalling_daily_release(tmp_path, monkeypatch):
    baseline(tmp_path)
    market = tmp_path / "base"
    root = initialize(tmp_path / "increment", dict(config(), base_release={"root": str(market), "mode": "current"}))
    with closing(IncrementStore(root)) as store:
        store.seed([])
        store.config["minute_workers"] = 1
        securities = [f"{i}.XSHG" for i in range(600000, 600012)]
        store.plan(DAY, [member(s) for s in securities])
        calls = []
        def blocked(source):
            def get(*args):
                calls.append(source)
                raise SourceBlocked(source)
            return get
        monkeypatch.setattr(collector, "fetch_minute", blocked("sina"))
        monkeypatch.setattr(backup, "fetch", blocked("eastmoney"))
        assert collector.collect_minutes(store, DAY, Captures(root / "http"), lambda: False) == 1
        assert calls == ["sina", "eastmoney"]
        assert store.minute_sources_blocked
        assert dict(store.db.execute("SELECT state,count(*) FROM jobs WHERE kind='minute' GROUP BY state")) == {
            "pending": 11, "failed": 1}
        with store.db:
            store.db.execute("UPDATE jobs SET state='done' WHERE kind != 'minute'")
    assert publish_increment(root, release_root=market, free_reserve_bytes=0)["unchanged"]
    # Even old jobs marked done after HTTP 200 with an empty body are not an empty release.
    with closing(IncrementStore(root)) as store, store.db:
        store.cover(DAY, SECURITY, "minute", {"state": "empty_unknown", "observed_count": 0})
        store.db.execute("UPDATE jobs SET state='done' WHERE kind='minute'")
    assert publish_increment(root, release_root=market, free_reserve_bytes=0)["unchanged"]
    with closing(IncrementStore(root)) as store, store.db:
        store.finish(DAY, SECURITY, "minute", error="minute source unavailable")
        store.capture({"sha256": "asset", "path": "fixture"})
        store.observe("sohu", "1d", SECURITY, DAY, normalize_values(native(DAY)), "asset", 0, DAY+"T13:00:00Z")
        store.cover(DAY, SECURITY, "daily", {"state": "complete", "observed_count": 1})
    assert publish_increment(root, release_root=market, free_reserve_bytes=0)["published_days"] == [DAY]
    assert len(MarketRelease(market).read("bars_1d", SECURITY, DAY, DAY)) == 1


def test_offline_complete_equity_day_replaces_only_partial_sina_and_records_specific_repair(tmp_path, monkeypatch):
    baseline(tmp_path)
    market = tmp_path / "base"
    root = initialize(tmp_path / "increment", dict(config(), base_release={"root": str(market), "mode": "current"}))
    with closing(IncrementStore(root)) as store, store.db:
        store.seed([])
        store.plan(DAY, [member(SECURITY)])
        store.finish(DAY, SECURITY, "daily")
        store.finish(DAY, SECURITY, "factor")
        store.config["minute_eastmoney_fallback"] = False
        monkeypatch.setattr(collector, "fetch_minute", lambda http,*args: http.receipt(
            json.dumps([native(DAY + " 09:31:00")]).encode(), "sina"))
        assert collector.collect_minutes(store, DAY, Captures(root / "http"), lambda: False) == 1
    first = publish_increment(root, release_root=market, free_reserve_bytes=0)
    partial = MarketRelease(market, first["release_id"])
    def bars(release):
        return release.read("bars_1m", SECURITY, DAY+"T00:00:00+08:00", DAY+"T23:59:59+08:00")
    assert [r["series_id"] for r in bars(partial)] == [6]
    inbox = tmp_path / "inbox"
    labels = sorted(session_labels(DAY))
    minute = inbox / "minute-shares-cny" / "valid.csv"
    items = [["SH.600000", k, 10, 11, 9, 10.1, 10, 100, 1010] for k in labels]
    _csv(minute, [BAR_HEADER, *items[:-1]])
    wrong = [["SH.510300", DAY, 10, 11, 9, 10.1, 10, 100, 1010],
             ["SH.000300", DAY, 10, 11, 9, 10.1, 10, 100, 1010]]
    _csv(inbox / "daily-lots-kcny" / "wrong.csv", [BAR_HEADER, *wrong])
    preview = offline_dropbox(market, inbox)
    assert preview["counts"]["invalid_rows"] == 2 and not preview["counts"].get("would_add_rows")
    _csv(minute, [BAR_HEADER, *items])
    preview = offline_dropbox(market, inbox)
    assert preview["counts"]["would_add_rows"] == 240 and preview["counts"]["replaced_partial_sina_days"] == 1
    published = offline_dropbox(market, inbox, confirmed_import=preview["import_id"], expected_parent=partial.sha256)
    latest = MarketRelease(market)
    assert published["added_rows"] == 240 and {r["series_id"] for r in bars(latest)} == {7}
    assert len(bars(latest)) == 240 and len(bars(partial)) == 1
    assert latest.manifest["offline_bar_imports"][preview["import_id"]]["repaired_gaps"] == [{
        "day": DAY, "kind": "minute", "security": SECURITY, "previous_state": "partial",
        "collection_digest": partial.manifest["free_daily_updates"][DAY]}]


@pytest.mark.parametrize(("initial_sina", "repair"), [(True, None), (False, "sina"), (False, "cmes")])
def test_eastmoney_valid_fragment_is_standalone_and_complete_repairs_do_not_stitch(
        tmp_path, monkeypatch, initial_sina, repair):
    baseline(tmp_path)
    market = tmp_path / "base"
    root = initialize(tmp_path / "increment", dict(config(), base_release={"root": str(market), "mode": "current"}))
    grid = sorted(session_labels(DAY))
    # Different valid labels on the two feeds make an accidental splice visible.
    eastmoney_rows = trends(DAY)[2:5]
    eastmoney_rows[1] = eastmoney_rows[1].replace(",10,10,11,9,", ",0,10,11,9,")
    monkeypatch.setattr(backup, "fetch", lambda http, *args: http.receipt(response(eastmoney_rows), backup.SOURCE))
    primary_rows = [native(grid[0])] if initial_sina else []
    monkeypatch.setattr(collector, "fetch_minute", lambda http, *args: http.receipt(
        json.dumps(primary_rows).encode(), "sina"))
    http = Captures(root / "http")
    with closing(IncrementStore(root)) as store, store.db:
        store.seed([])
        store.plan(DAY, [member(SECURITY)])
        store.finish(DAY, SECURITY, "daily")
        store.finish(DAY, SECURITY, "factor")
        assert collector.collect_minutes(store, DAY, http, lambda: False) == 1
        coverage = json.loads(store.db.execute("SELECT body FROM coverage WHERE kind='minute'").fetchone()[0])
        assert coverage["state"] == "partial"
        assert coverage["missing_regular_labels"] == (239 if initial_sina else 238)
        if not initial_sina:
            assert coverage["source"] == backup.SOURCE
            assert coverage["quarantined"] == 1
    partial_result = publish_increment(root, release_root=market, free_reserve_bytes=0)
    partial = MarketRelease(market, partial_result["release_id"])
    def product(release, start="09:31:00", end="15:00:00"):
        binding = {"market_release": {**release.receipt(), "root": str(market)}}
        return minute_prices(binding, SECURITY, f"{DAY}T{start}+08:00", f"{DAY}T{end}+08:00",
                             release=release)["rows"]
    old = product(partial)
    assert len(old) == (1 if initial_sina else 2)
    assert {r["source"] for r in old} == ({"sina"} if initial_sina else {backup.SOURCE})
    if initial_sina:
        assert not product(partial, "09:32:00", "09:34:00")
        return
    assert not product(partial, "09:33:00", "09:33:00")  # quarantine is a real hole
    if repair == "sina":
        # A different partial Sina capture must not replace the published fragment.
        primary_rows.extend(native(k) for k in grid[:10])
        with closing(IncrementStore(root)) as store:
            collector.reopen_minute_gaps(store, DAY, DAY, retry_sources=True)
            assert collector.collect_minutes(store, DAY, http, lambda: False) == 1
            coverage = json.loads(store.db.execute("SELECT body FROM coverage WHERE kind='minute'").fetchone()[0])
            assert coverage["source"] == backup.SOURCE and coverage["observed_count"] == 2
        publish_increment(root, release_root=market, free_reserve_bytes=0)
        assert product(MarketRelease(market)) == old
        primary_rows[:] = [native(k) for k in grid]
        with closing(IncrementStore(root)) as store:
            collector.reopen_minute_gaps(store, DAY, DAY, retry_sources=True)
            assert collector.collect_minutes(store, DAY, http, lambda: False) == 1
        publish_increment(root, release_root=market, free_reserve_bytes=0)
    else:
        inbox = tmp_path / "inbox"
        minute = inbox / "minute-shares-cny" / "complete.csv"
        _csv(minute, [BAR_HEADER, *[["SH.600000", k, 10, 11, 9, 10.1, 10, 100, 1010] for k in grid]])
        preview = offline_dropbox(market, inbox)
        assert preview["counts"]["replaced_partial_eastmoney_days"] == 1
        result = offline_dropbox(market, inbox, confirmed_import=preview["import_id"], expected_parent=partial.sha256)
        assert result["added_rows"] == 240
    repaired = product(MarketRelease(market))
    assert len(repaired) == 240 and {r["source"] for r in repaired} == {repair}
    assert product(partial) == old
