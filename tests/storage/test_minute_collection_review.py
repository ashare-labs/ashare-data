import json
from contextlib import closing

from ashare_data.market import daily_increment as collector
from ashare_data.market.increment import normalize_values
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
