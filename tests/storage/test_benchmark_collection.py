import json
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from ashare_data.market.benchmarks import DEFAULT_BENCHMARKS, collect_benchmarks
from ashare_data.market.increment import normalize_values
from ashare_data.market.increment_schedule import due_plan
from ashare_data.product.market_release import ReleasedDailyProduct
from ashare_data.storage.daily_increment import IncrementStore, initialize
from ashare_data.storage.increment_release import publish_increment

from test_daily_increment import config, member, native
from test_daily_increment_release import baseline


class TencentFixture:
    def __init__(self, root):
        self.root = root
        self.history = SimpleNamespace(refresh=False)
        self.requested = []
        self.unavailable = {"sh000905"}

    def get(self, url, referer):
        assert self.history.refresh
        symbol, period, start, end, *_ = parse_qs(urlsplit(url).query)["param"][0].split(",")
        self.requested.append((symbol, start))
        assert start == end and period == "day"
        bars = [] if symbol in self.unavailable else [[start, "4100", "4150", "4160", "4090", "101"]]
        return json.dumps(
            {"code": 0, "data": {symbol: {"day": bars}}}
        ).encode(), [{"sha256": symbol + start, "received_at": "2024-01-03T12:30:00Z"}]


def test_collect_publish_benchmarks_and_stock_without_waiting_for_failed_index(tmp_path):
    base = baseline(tmp_path)
    binding = dict(root=str(tmp_path / "base"), mode="current")
    updater = initialize(
        tmp_path / "increment",
        dict(config(), base_release=binding, benchmark_securities=list(DEFAULT_BENCHMARKS)),
    )
    day = "2024-01-03"
    store = IncrementStore(updater)
    http = TencentFixture(updater)
    try:
        store.seed([])
        store.plan(day, [member("600000.XSHG")])
        with store.db:
            store.db.executemany(
                "INSERT INTO calendar VALUES(?,?,'test')",
                [(day, 1), ("2024-01-06", 0)],
            )
            asset = store.capture(dict(sha256="stock-bars", path="stock-source", source="sohu"))
            store.observe("sohu", "1d", "600000.XSHG", day, normalize_values(native(day + " 09:31:00")),
                          asset, 0, "2024-01-03T12:30:00Z")
            for kind in ("daily", "minute", "factor"):
                store.cover(day, "600000.XSHG", kind, dict(state="complete", observed_count=1))
                store.finish(day, "600000.XSHG", kind)
        collect_benchmarks(store, "2024-01-06", http)
        assert not http.requested
        collect_benchmarks(store, day, http)
        assert http.requested == [("sh000300", day), ("sh000905", day)]
        assert store.report(day)["kinds"]["benchmark"]["missing"] == 1
        assert day in due_plan(
            store, datetime(2024, 1, 3, 21, tzinfo=ZoneInfo("Asia/Shanghai")), fetch_calendar=False,
        )["benchmark_days"]
        assert day not in due_plan(
            store, datetime(2024, 1, 3, 21, tzinfo=ZoneInfo("Asia/Shanghai")), fetch_calendar=False,
        )["days"]
    finally:
        store.close()

    result = publish_increment(updater)
    product = ReleasedDailyProduct({"market_release": dict(
        root=binding["root"], release_id=2, manifest_sha256=result["manifest_sha256"],
    )})
    prices = product.prices(["600000.XSHG", "000300.XSHG"], day, day)
    assert {row["security"] for row in prices["rows"]} == {"600000.XSHG", "000300.XSHG"}
    item = next(x for x in prices["rows"] if x["security"] == "000300.XSHG")
    assert float(item["close"]) == 4150 and item["volume"] is None and item["source"] == "tencent"
    assert prices["price_units"] == {"600000.XSHG": "CNY/share", "000300.XSHG": "index_point"}
    assert product.release.instruments["000905.XSHG"]["asset_class"] == "index"
    assert product.release.manifest["free_daily_coverage"][day]["kinds"]["benchmark"]["missing"] == 1
    assert product.release.release_id > base["release_id"]

    store = IncrementStore(updater)
    http.unavailable.clear()
    try:
        collect_benchmarks(store, day, http)
        assert http.requested[-1] == ("sh000905", day) and len(http.requested) == 3
    finally:
        store.close()
    updated = publish_increment(updater)
    product = ReleasedDailyProduct({"market_release": dict(
        root=binding["root"], release_id=3, manifest_sha256=updated["manifest_sha256"],
    )})
    assert len(product.prices(["000300.XSHG", "000905.XSHG"], day, day)["rows"]) == 2
    assert product.release.manifest["free_daily_coverage"][day]["kinds"]["benchmark"]["missing"] == 0
    assert publish_increment(updater)["unchanged"]


def test_run_receipt_distinguishes_deferred_publish(tmp_path):
    from ashare_data.cli.daily_increment import main
    from ashare_data.storage.daily_increment import IncrementStore

    missing = tmp_path / "unmounted-formal"
    updater = initialize(
        tmp_path / "increment", dict(config(), base_release=dict(root=str(missing), mode="current"))
    )
    day = "2026-11-28"
    store = IncrementStore(updater)
    with store.db:
        store.db.execute("INSERT INTO calendar VALUES(?,0,'test')", (day,))
    store.close()
    report = updater / "run.json"
    result = main(["run", "--root", str(updater), "--date", day, "--phase", "benchmark",
                   "--run-report", str(report), "--publish-if-mounted"])
    assert result == 0
    state = json.loads(report.read_bytes())
    assert state["status"] == "deferred" and state["planned_days"] == [day] and state["deferred"]
    assert state["completed_at"] >= state["actual_run_at"]
    assert "manifest_sha256" not in state
