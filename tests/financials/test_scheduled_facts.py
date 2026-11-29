from datetime import datetime, timezone
import gzip
import json
import sqlite3

import pytest

from ashare_data.core.model import DataError
from ashare_data.financials import expansion as e
from ashare_data.providers import scheduled_facts as src
from ashare_data.product.released_corporate import ReleasedCorporateView
from ashare_data.product.released_references import ReleasedReferences
from ashare_data.storage.market_release import MarketRelease, ReleaseWriter, canonical
from ashare_data.storage.scheduled_facts import row, publish

S = "600900.XSHG"
HASH = "1" * 64
DAY = "2026-09-30"
NOW = "2026-10-26T18:00:00+08:00"
LATER = "2026-11-10T18:00:00+08:00"


@pytest.fixture
def market(tmp_path):
    root = tmp_path / "market"
    with ReleaseWriter(root, free_reserve_bytes=0) as writer:
        p = root / "work" / "prior.sqlite3"
        db = sqlite3.connect(p)
        db.executescript("""
            CREATE TABLE release_instruments(instrument_id INTEGER,security TEXT,name TEXT,asset_class TEXT);
            CREATE TABLE release_identifiers(security TEXT,instrument_id INTEGER);
            CREATE TABLE calendar(date TEXT);
            INSERT INTO release_instruments VALUES(1,'600900.XSHG','长江电力','equity');
            INSERT INTO release_identifiers VALUES('600900.XSHG',1);
            INSERT INTO calendar VALUES('2026-10-26');
        """)
        db.close()
        writer.publish(dict(metadata=writer.object(p, "sqlite3"), files=[], input_dispositions={}, rules={}),
                       expected_parent=None)
    return root


def report(value, observed):
    return row("filing", S, "lrb", DAY, observed, "sina", HASH,
               dict(period_end=DAY, announcement_date="2026-10-25",
                    source_revision_id="version-" + value, metrics={"net_profit": {"value": value}}))


def test_formal_pit_revisions_and_inherited_object_conservation(market, monkeypatch):
    old = MarketRelease(market)
    import ashare_data.storage.market_release as mr

    original = mr.sha_file
    meta_file = old.root / old.manifest["metadata"]["path"]
    def skip_large_base(path):
        if path == meta_file:
            raise AssertionError("inherited metadata must not be hashed again in incremental publication")
        return original(path)
    monkeypatch.setattr(mr, "sha_file", skip_large_base)
    after = publish(market, [report("10", NOW)])
    assert not after["unchanged"]
    assert publish(market, [report("10", NOW)])["unchanged"]
    assert old.scheduled_facts().financial_report(S, "lrb", DAY, as_of=LATER) is None
    first = MarketRelease(market)
    publish(market, [report("20", LATER)])
    release = MarketRelease(market)
    pit = release.scheduled_facts()
    assert first.manifest["metadata"] == release.manifest["metadata"] == old.manifest["metadata"]
    assert pit.financial_report(S, "lrb", DAY, as_of="2026-10-25T23:59:59+08:00") is None
    assert pit.financial_report(S, "lrb", DAY, as_of=NOW)["body"]["metrics"]["net_profit"]["value"] == "10"
    assert pit.financial_report(S, "lrb", DAY, as_of=LATER)["body"]["metrics"]["net_profit"]["value"] == "20"
    assert len(pit.financial_versions(S, "lrb", DAY, as_of=LATER)) == 2
    bad = dict(release.manifest)
    bad.pop("scheduled_facts")
    with ReleaseWriter(market) as writer, pytest.raises(DataError, match="Preserve prior"):
        writer.publish(bad, expected_parent=release.release_id, verify_unchanged=False)


def test_status_corporate_and_native_factor_consumer(market):
    day = "2026-10-26"
    state = row("security_status", S, "daily", day, NOW, "baostock", HASH, dict(suspended=True, st=True))
    lifetime = row("security_lifetime", S, "lifetime", "2003-11-18", NOW, "baostock", HASH,
                   dict(listed_on="2003-11-18", delisted_on="2026-10-30"))
    factor = row("factor", S, "bao_native", day, NOW, "baostock", HASH,
                 dict(coefficients={"foreAdjustFactor": "0.911"}))
    event = row("distribution", S, "evt", day, NOW, "baostock", HASH, dict(
        type="distribution", source_status="operate_year_distribution",
        fields=dict(ex_date=day, record_date="2026-10-23", payment_date=day,
                    cash_per_share="0.187", bonus_share_ratio="0", capitalization_share_ratio="0"),
        cash_basis="gross_pre_tax_per_old_eligible_share", currency="CNY", native_fields={},
    ))
    publish(market, [state, lifetime, factor, event])
    release = MarketRelease(market)
    facts = release.scheduled_facts()
    assert facts.security_status(S, day, as_of="2026-10-26T09:30:00+08:00") is None
    assert facts.security_status(S, "2026-10-27", as_of=LATER) is None  # no carry-forward
    assert facts.security_lifetime(S, "2003-11-17", as_of=NOW)["listed"] is False
    assert facts.security_lifetime(S, "2026-10-30", as_of=LATER)["listed"] is False
    assert facts.security_lifetime(S, day, as_of=NOW)["listed"] is True
    assert str(facts.factor_event(S, day, as_of=NOW)["coefficients"]["foreAdjustFactor"]) == "0.911"
    with pytest.raises(DataError, match="No observed"):
        facts.factor_event(S, "2026-10-27", as_of=LATER)
    with pytest.raises(DataError, match="not CMES"):
        facts.factor_event(S, day, as_of=NOW, basis="cmes")
    refs = ReleasedReferences(release.receipt(), release.receipt(), release=release)
    try:
        material = ReleasedCorporateView(refs, [S], day, day).events([S], start=day, end=day)
        assert material["rows"][0]["fields"]["payment_date"]["value"] == day
        assert material["rows"][0]["fields"]["cash_per_share"]["value"] == "0.187"
        info, _ = refs.market([S], day, day, [day], [])
        assert info["rows"][0]["suspended"]["value"] is True
        assert info["rows"][0]["is_st"]["value"] is True
    finally:
        refs.close()


def test_discovery_daily_change_scope_and_missing_bao_state(market):
    release = MarketRelease(market)
    class Http:
        def get(self, url, referer):
            assert "np-anotice-stock.eastmoney.com" in url
            docs = [{"title": "长江电力：2026年第三季度报告（更正后）",
                     "art_code": "AN202610261", "notice_date": "2026-10-26 00:00:00",
                     "codes": [{"ann_type": "A", "stock_code": "600900"}]}]
            return canonical(dict(data=dict(total_hits=1, list=docs))), [
                dict(received_at=NOW, sha256=HASH)]
    scope, notices, summary = src.select_notices(Http(), "2026-10-25", "2026-10-26", release)
    assert scope == {S: ["sina_balance", "sina_income", "sina_cashflow"]}
    assert summary["complete_returned_index"] is True
    assert notices[0]["effective_date"] == "2026-10-26"
    data, gaps = src.bao_rows("2026-10-26", {}, release.identifiers)
    assert not data and len(gaps) == 3


def test_actual_cli_path_uses_known_capture_and_queries_through_release(market, tmp_path, monkeypatch, capsys):
    from ashare_data.cli import main

    day = "2026-10-26"
    updater = tmp_path / "updater"
    updater.mkdir()
    db = sqlite3.connect(updater / "control.sqlite3")
    db.executescript("CREATE TABLE calendar(day TEXT, is_open INTEGER); INSERT INTO calendar VALUES('2026-10-26', 0)")
    db.close()
    stage = tmp_path / "stage"
    capture = stage / day / "sina"
    src.prepare_sina(capture, day, [S], lookback_days=550)
    _, spec, tasks = e.load_batch(capture)
    for task in tasks:
        if task["kind"] not in src.e.STATEMENTS:
            continue
        native = {"result": {"status": {"code": 0}, "data": {"report_count": "1",
                  "report_date": [{"date_value": "20260930"}],
                  "report_list": {"20260930": {"rType": "合并期末", "rCurrency": "CNY",
                      "publish_date": "20261025", "data": [{"item_field": "NETPROFIT",
                      "item_title": "净利润", "item_value": "17"}]}}}}}
        raw = e.encoded(native)
        sha = e.digest(raw)
        capture_ref = e.artifact(capture, f"raw/{task['id']}.gz", gzip.compress(raw, mtime=0))
        receipt = dict(task_id=task["id"], attempts=[dict(response_sha256=sha)], observed_at=NOW,
                       raw=capture_ref)
        e.normalize_saved(capture, spec, task, receipt, raw)
        e.atomic(capture / "receipts" / (task["id"] + ".json"), e.encoded(receipt))
    monkeypatch.setattr(e, "run", lambda *args, **kwargs: None)  # fixtures are retained HTTP originals
    assert main(["scheduled-facts", "run", "--release-root", str(market), "--updater-root",
                 str(updater), "--stage", str(stage), "--date", day, "--security", S]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["offerings"]["filing"] == 3
    assert result["known_trade_day"] is False
    assert result["pending"] == {"pending": 1}
    assert main(["scheduled-facts", "query", "--release-root", str(market), "--security", S,
                 "--kind", "filing", "--statement", "lrb", "--date", DAY, "--as-of", NOW]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["data"][0]["body"]["metrics"]["net_profit"]["value"] == "17"


def test_baostock_payment_is_explicit_and_both_clocks_are_retained():
    native = dict(code="sh.600900", dividOperateDate="2026-10-26", dividRegistDate="2026-10-23",
                  dividPayDate="2026-10-27", dividCashPsBeforeTax="0.187", dividStocksPs="0")
    batch = dict(status="ok", fields=list(native), rows=[native], observed_at=NOW,
                 request=dict(method="query_dividend_data", params=dict(code="sh.600900", year="2026", yearType="operate")),
                 capture_sha256=HASH)
    [fact], gap = src.bao_distribution_rows(batch, S, "2026")
    assert gap is None
    assert fact["effective_date"] == "2026-10-26"
    assert json.loads(fact["body"])["fields"]["payment_date"] == "2026-10-27"
    assert datetime.fromisoformat(fact["observed_at"]).tzinfo == timezone.utc


def test_due_recovers_recent_deferred_publication_without_future_run(tmp_path):
    from ashare_data.cli.scheduled_facts import SHANGHAI, due_days, run
    stage = tmp_path / "facts"
    evening = datetime(2026, 11, 27, 22, 5, tzinfo=SHANGHAI)
    assert list(due_days(stage, evening)) == ["2026-11-27"]
    result = run(tmp_path / "disk-unmounted", tmp_path / "updater", stage, "2026-11-27")
    assert result["publication_state"] == "waiting_for_market"
    overnight = datetime(2026, 11, 28, 1, 5, tzinfo=SHANGHAI)
    assert list(due_days(stage, overnight)) == ["2026-11-27"]
    assert not (tmp_path / "disk-unmounted").exists()
    assert (stage / "2026-11-27" / "result.json").is_file()


def _sina_html(tables):
    return ('<script>var page_symbol="sh600900";</script>' + ''.join(
        '<table id="' + name + '">' + ''.join('<tr>' + ''.join('<td>' + cell + '</td>'
        for cell in cells) + '</tr>' for cells in rows) + '</table>' for name, rows in tables
    )).encode("gb18030")


def test_rotation_event_supplements_from_actual_provider_fields_and_reconciles(market):
    # A 550-day rotation finds a prior-year mixed distribution, without a current-day factor/notice.
    ex, record, implemented, planned = "2025-10-27", "2025-10-24", "2025-10-21", "2025-04-01"
    fields = dict(ex_date=ex, record_date=record, announcement_date=implemented,
                  cash_per_share="0.187", capitalization_share_ratio="0.4", bonus_share_ratio="0")
    summary = row("distribution", S, "distribution|" + ex + "|" + record, ex, NOW, "sina_actions", HASH,
                  dict(type="distribution", fields=fields, cash_basis="gross_pre_tax_per_old_eligible_share",
                       currency="CNY", source_status="实施", native_fields=[]))
    assert src.dividend_requests("2026-11-29", [], [summary]) == {S: {"2025"}}
    native = dict(code="sh.600900", dividOperateDate=ex, dividRegistDate=record,
                  dividPlanAnnounceDate=planned, dividPlanDate=implemented,
                  dividPayDate="2025-10-30", dividStockMarketDate="2025-10-29",
                  dividCashPsBeforeTax="0.187", dividReserveToStockPs="0.4", dividStocksPs="0")
    batch = dict(status="ok", fields=list(native), rows=[native], observed_at=NOW,
                 request=dict(method="query_dividend_data", params=dict(code="sh.600900", year="2025", yearType="operate")),
                 capture_sha256=HASH)
    [bao], gap = src.bao_distribution_rows(batch, S, "2025")
    assert not gap
    body = json.loads(bao["body"])
    assert (body["fields"]["announcement_date"], body["fields"]["plan_announcement_date"]) == (implemented, planned)
    assert not body["fields"].get("share_credit_date")
    # Old immutable receipts can coexist with a corrected replay, from the same raw source.
    body["fields"].pop("plan_announcement_date")
    body["fields"]["announcement_date"] = planned
    old = row("distribution", S, bao["key"], ex, NOW, "baostock", HASH, body)
    class BothDates:
        def get(self, url, referer):
            assert url.endswith("stockid=600900&type=1&end_date=" + implemented)
            return _sina_html([("sharebonusdetail", [
                ["转增比例（10转增）", "4.0"], ["送股比例（10送）", "0"], ["登记日", record],
                ["除息日", ex], ["上市日", "2025-10-29"], ["红利/配股起始日（送、转股到账日）", "2025-10-28"]])]), [
                    dict(sha256=HASH, received_at=NOW)]
    details, gaps = src.collect_share_credits([summary], BothDates())
    assert not gaps and len(details) == 1
    publish(market, [old, summary])
    publish(market, [bao, *details])
    release = MarketRelease(market)
    refs = ReleasedReferences(release.receipt(), release.receipt(), release=release)
    try:
        [event] = ReleasedCorporateView(refs, [S], ex, ex).events([S], start=ex, end=ex)["rows"]
        assert not event["conflicts"]
        assert {k: event["fields"][k]["value"] for k in ("announcement_date", "plan_announcement_date",
            "share_credit_date", "new_shares_tradable_date", "payment_date")} == dict(
                announcement_date=implemented, plan_announcement_date=planned, share_credit_date="2025-10-28",
                new_shares_tradable_date="2025-10-29", payment_date="2025-10-30")
    finally:
        refs.close()


@pytest.mark.parametrize("second, complete", [(["暂无配股数据"], True), ([], False)])
def test_only_two_explicit_empty_action_tables_clear_pending(tmp_path, second, complete):
    root, day = tmp_path / "sina", "2026-10-26"
    src.prepare_sina(root, day, [S], lookback_days=550, families_by_security={S: ["sina_actions"]})
    _, spec, [task] = e.load_batch(root)
    table_2 = [["配股方案(每10股配股股数)", "基准股本(股)"]] + ([second] if second else [])
    raw = _sina_html([("sharebonus_1", [["分红方案(每10股)", "派息(税前)(元)"], ["暂无分红数据"]]),
                      ("sharebonus_2", table_2)])
    sha = e.digest(raw)
    receipt = dict(task_id=task["id"], attempts=[dict(response_sha256=sha)], observed_at=NOW,
                   raw=e.artifact(root, "raw/test.gz", gzip.compress(raw)))
    e.normalize_saved(root, spec, task, receipt, raw)
    e.atomic(root / "receipts" / (task["id"] + ".json"), e.encoded(receipt))
    [coverage], gaps = src.sina_observations(root, day)
    assert (not gaps) == complete
    assert json.loads(coverage["body"])["state"] == ("provider_reported_empty" if complete else "empty_unknown")


@pytest.mark.parametrize("broken", [False, True])
def test_fact_cli_separates_provider_not_supplied_from_parse_failure(market, tmp_path, monkeypatch, capsys, broken):
    from ashare_data.cli import main
    from ashare_data.product.collection_status import facts_run

    day = "2026-10-26"
    updater, stage = tmp_path / "updater", tmp_path / "stage"
    updater.mkdir()
    with sqlite3.connect(updater / "control.sqlite3") as db:
        db.executescript("CREATE TABLE calendar(day TEXT, is_open INTEGER); INSERT INTO calendar VALUES('2026-10-26', 0)")
    capture = stage / day / "sina"
    src.prepare_sina(capture, day, [S], lookback_days=550)
    _, spec, tasks = e.load_batch(capture)
    for task in tasks:
        if task["kind"] == "sina_actions":
            raw = _sina_html([("sharebonus_1", [["分红方案(每10股)", "派息(税前)(元)"], ["暂无分红数据"]]),
                              ("sharebonus_2", [["配股方案(每10股配股股数)", "基准股本(股)"], ["暂无配股数据"]])])
        elif broken and task["kind"] == "sina_balance":
            raw = b"not json"
        else:
            raw = e.encoded(dict(result=dict(status=dict(code=0),
                       data=dict(report_count=0, report_date=[], report_list={}))))
        receipt = dict(task_id=task["id"], attempts=[dict(response_sha256=e.digest(raw))], observed_at=NOW,
                       raw=e.artifact(capture, f"raw/{task['id']}.gz", gzip.compress(raw)))
        e.normalize_saved(capture, spec, task, receipt, raw)
        e.atomic(capture / "receipts" / (task["id"] + ".json"), e.encoded(receipt))
    monkeypatch.setattr(e, "run", lambda *a, **k: None)
    code = main(["scheduled-facts", "run", "--release-root", str(market), "--updater-root", str(updater),
                 "--stage", str(stage), "--date", day, "--security", S])
    out = json.loads(capsys.readouterr().out)
    assert out["publication_state"] == "published"
    assert out["error_count"] == code == int(broken)
    assert out["provider_limitations"] == {"provider_report_not_supplied": 3 - int(broken)}
    status = facts_run(stage / day / "result.json")
    assert status["status"] == ("failed" if broken else "succeeded")
    assert status["health"]["provider_limited_count"] == 3 - int(broken)


def test_baseline_snapshot_dates_remain_source_null():
    from ashare_data.product.released_corporate import _observation

    event = _observation(dict(source="cmes", event_type="distribution", event_id="baseline", security=S,
                              ex_date="2026-10-26", record_date="2026-10-23", gross_cash="0.187",
                              bonus_ratio="0.1", shares_tradable_date="2026-10-27"), {})
    assert event["fields"]["payment_date"] is None
    assert event["fields"].get("share_credit_date") is None
    assert event["fields"]["new_shares_tradable_date"] == "2026-10-27"
