"""Exercise the shipped CLI against small immutable released contents."""

import csv
from decimal import Decimal
import json
import shutil
import subprocess
import sys
from zipfile import ZipFile

from ashare_data.storage.cmes_release import import_cmes
from ashare_data.storage.market_release import MarketRelease
from ashare_data.product.market_release import ReleasedDailyProduct


STOCK = "600000.XSHG"
BAR_HEADER = ["股票代码", "时间", "开盘价", "最高价", "最低价", "收盘价", "昨收价", "成交量", "成交额"]


def _csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fp:
        csv.writer(fp).writerows(rows)
    return path


def _daily(path, *days, code="SH.600000"):
    return _csv(path, [BAR_HEADER, *[
        [code, date, "10", "11", "9", close, "9.8", "1.25", "1.25"]
        for date, close in days
    ]])


def _minute(path, day, label_start=31, labels=1):
    return _csv(path, [BAR_HEADER, *[
        ["SH.600000", f"{day} 09:{minute}:00", "10", "11", "9", "10.2", "10", "100", "1020"]
        for minute in range(label_start, label_start + labels)
    ]])


def _baseline(tmp_path):
    root = tmp_path / "formal"
    daily = _daily(tmp_path / "base-daily.csv", ("2024-01-02", "10"), ("2024-01-04", "10.2"))
    extra = _daily(tmp_path / "sz.csv", ("2024-01-02", "10"), code="SZ.000001")
    minute = _minute(tmp_path / "existing-minute.csv", "2024-01-02")
    calendars = [
        _csv(tmp_path / f"{venue}.csv", [["交易所", "时间", "是否交易", "上一交易日"],
                                        [venue, "2024-01-02", 1, "2023-12-29"],
                                        [venue, "2024-01-03", 1, "2024-01-02"],
                                        [venue, "2024-01-04", 1, "2024-01-03"]])
        for venue in ("SSE", "SZSE")
    ]
    st = _csv(tmp_path / "st.csv", [
        ["股票代码", "股票名称", "时间", "类型", "类型名称"],
        ["SH.600000", "ST测试", "2024-01-02", "ST", "风险警示板"],
        ["SZ.000001", "ST另一只", "2024-01-02", "ST", "风险警示板"],
        ["SH.600000", "ST测试", "2024-01-04", "ST", "风险警示板"],
    ])
    import_cmes(root, daily=[daily, extra], minute=[minute], minute_profile="minute-shares-cny",
                calendars=calendars, st=[st], free_reserve_bytes=0)
    return root


def _run(*args, status=0):
    run = subprocess.run([sys.executable, "-m", "ashare_data.cli", "offline", *map(str, args)],
                         capture_output=True, text=True)
    assert run.returncode == status, run.stdout + run.stderr
    return json.loads(run.stdout)


def _pub_args(root, inbox, preview):
    return ("publish", "--release-root", root, "--inbox", inbox,
            "--confirm", preview["import_id"], "--parent", preview["release"]["manifest_sha256"])


def test_preview_publish_replay_and_relocatable_sample(tmp_path):
    root = _baseline(tmp_path)
    inbox = tmp_path / "inbox"
    _daily(inbox / "daily-lots-kcny" / "new.csv",
           ("2024-01-02", "9.5"), ("2024-01-03", "10.3"), ("2024-01-04", "10.2"))
    min_fixture = _minute(tmp_path / "min-fixture.csv", "2024-01-02", label_start=31, labels=2)
    package = inbox / "minute-shares-cny" / "minute.zip"
    package.parent.mkdir()
    with ZipFile(package, "w") as archive:
        archive.write(min_fixture, "SH.600000.csv")
    (inbox / "ignored.log").write_text("not a CMES package")
    pointer = (root / "CURRENT.json").read_bytes()
    preview = _run("preview", "--release-root", root, "--inbox", inbox)
    assert preview["ignored_paths"] == ["ignored.log"]
    assert preview["counts"] == {"input_rows": 5, "existing_conflict_rows": 1,
                                 "existing_equal_rows": 2, "would_add_rows": 2,
                                 "equal_package_rows": 0}
    assert preview["gaps"] == [{"security": STOCK, "trade_date": "2024-01-02",
                                "missing_regular_minutes_before": 239,
                                "missing_regular_minutes_after": 238}]
    assert (root / "CURRENT.json").read_bytes() == pointer
    publish = _run(*_pub_args(root, inbox, preview))
    assert publish["added_rows"] == 2 and publish["publication"]["release_id"] == 2
    replay = _run(*_pub_args(root, inbox, preview))
    assert replay["already_applied"] and replay["release"]["release_id"] == 2
    official = MarketRelease(root)
    assert not official.manifest.get("free_daily_updates")
    assert official.read("bars_1d", STOCK, "2024-01-02", "2024-01-02")[0]["close_price"] == 10
    assert official.read("bars_1d", STOCK, "2024-01-03", "2024-01-03")[0]["close_price"] == Decimal("10.3")
    merged_minute = official.read("bars_1m", STOCK, "2024-01-02T09:31:00+08:00", "2024-01-02T09:32:00+08:00")
    assert len(merged_minute) == 2 and merged_minute[-1]["source_member"] == "SH.600000.csv"
    assert merged_minute[-1]["source_row"] == 3

    destination = tmp_path / "sample"
    pinned = MarketRelease(root, 1)
    clean = (root / "CURRENT.json").read_bytes()
    result = _run("export-sample", "--release-root", root, "--release-id", 1,
                  "--manifest-sha256", pinned.sha256, "--destination", destination,
                  "--security", STOCK, "--start", "2024-01-02", "--end", "2024-01-03",
                  "--types", "bars_1d", "bars_1m", "calendar", "security_status")
    assert result["source_manifest_sha256"] == pinned.sha256
    assert result["counts"] == {"bars_1d": 1, "bars_1m": 1,
        "calendar": {"calendar": 3, "cmes_calendar": 6},
        "security_status": {"listing_facts": 0, "cmes_st": 2}}
    assert (root / "CURRENT.json").read_bytes() == clean
    restored = shutil.move(destination, tmp_path / "sample-on-air")
    sample = MarketRelease(restored)
    assert set(sample.identifiers) == {STOCK}
    assert sample.read("bars_1d", STOCK, "2024-01-02", "2024-01-04") ==         pinned.read("bars_1d", STOCK, "2024-01-02", "2024-01-03")
    product = ReleasedDailyProduct({"market_release": {"root": str(restored),
        "release_id": 1, "manifest_sha256": sample.sha256}})
    rows = product.prices([STOCK], "2024-01-02", "2024-01-02")
    assert Decimal(rows["rows"][0]["close"]) == 10
    assert sample.manifest["sample"]["source_release_id"] == 1


def test_stale_preview_and_changed_input_leave_current_untouched(tmp_path):
    root = _baseline(tmp_path)
    a, b = tmp_path / "first-inbox", tmp_path / "second-inbox"
    af = _daily(a / "daily-lots-kcny" / "new.csv", ("2024-01-03", "10.1"))
    _daily(b / "daily-lots-kcny" / "new.csv", ("2024-01-05", "10.2"))
    first = _run("preview", "--release-root", root, "--inbox", a)
    second = _run("preview", "--release-root", root, "--inbox", b)
    _daily(af, ("2024-01-03", "10.8"))
    bad = _run(*_pub_args(root, a, first), status=2)
    assert bad["error"]["code"] == "OFFLINE_INPUT_CHANGED"
    first = _run("preview", "--release-root", root, "--inbox", a)
    _run(*_pub_args(root, a, first))
    bad = _run(*_pub_args(root, b, second), status=2)
    assert bad["error"]["code"] == "MARKET_PARENT_CHANGED"
    assert MarketRelease(root).release_id == 2


def test_vendor_folder_recognition_and_whole_date_holes(tmp_path):
    root = _baseline(tmp_path)
    inbox = tmp_path / "inbox"
    _daily(inbox / "packages" / "split_daily" / "new.csv", ("2024-01-04", "10.2"))
    scoped = ("--start", "2024-01-02", "--end", "2024-01-04", "--security", STOCK)
    preview = _run("preview", "--release-root", root, "--inbox", inbox, *scoped)
    assert preview["packages"][0]["profile"] == "daily-lots-kcny"
    assert preview["packages"][0]["first_date"] == preview["packages"][0]["last_date"] == "2024-01-04"
    assert preview["gaps"] == [{"security": STOCK, "trade_date": "2024-01-03",
                                "missing_daily": True, "no_package_rows": True}]
    assert _run(*_pub_args(root, inbox, preview), *scoped)["unchanged"]
    assert MarketRelease(root).release_id == 1


def test_sample_scheduled_revisions_and_intact_membership_keep_production_readers(tmp_path):
    from ashare_data.product.membership import ReleasedMembership
    from ashare_data.providers.free_updates.membership_history import stage_historical
    from ashare_data.storage.membership_release import publish as publish_membership
    from ashare_data.storage.scheduled_facts import publish as publish_facts, row

    root = _baseline(tmp_path)
    after = "2024-01-03T10:30:00+08:00"
    revised = "2024-01-04T10:30:00+08:00"
    asset = "0" * 64
    publish_facts(root, [
        row("distribution", STOCK, "event-1", "2024-01-02", after, "sina_actions",
            asset, {"dividend_per_share": "1.20"}),
        row("distribution", STOCK, "event-1", "2024-01-02", revised, "sina_actions",
            asset, {"dividend_per_share": "1.25"}),
        row("distribution", STOCK, "event-2", "2024-01-08", "2024-01-08T10:30:00+08:00",
            "sina_actions", asset, {"dividend_per_share": "2.00"}),
        row("distribution", "000001.XSHE", "another", "2024-01-02", after, "sina_actions",
            asset, {"dividend_per_share": "5.00"}),
        row("filing", STOCK, "lrb", "2024-01-02", after, "sina", asset,
            {"source_revision_id": "excluded-by-type"}),
    ])
    membership = {
        "schema": "ad.reviewed_historical_membership.v1", "kind": "csi_index",
        "group": "000300", "effective_from": "2024-01-02", "effective_through": "2024-01-03",
        "published_at": "2024-01-02T08:30:00+08:00", "expected_count": 2,
        "members": [{"security": STOCK, "name": "Issuer one"},
                    {"security": "000001.XSHE", "name": "Issuer two"}],
        "evidence": {"authority": "Fixture index publisher", "document_id": "ann-2024-01-02",
                     "archive_url": "https://example.com/archive/ann-2024-01-02"},
    }
    archive = tmp_path / "membership.json"
    archive.write_text(json.dumps(membership))
    stage = tmp_path / "membership"
    history = stage_historical(stage, archive)
    archive.write_text(json.dumps({**membership, "group": "000905"}))
    unrelated = stage_historical(stage, archive)
    failed = tmp_path / "failed.json"
    failed.write_text(json.dumps({
        "kind": "csi_index", "group": "000300", "status": "failed", "members": [],
        "expected_count": 2, "effective_from": None, "effective_through": None,
        "observed_at": revised, "available_at": revised, "historical": False,
        "error": "Fixture unavailable",
    }))
    publish_membership(root, [history, unrelated, failed])
    formal = MarketRelease(root)
    before = (root / "CURRENT.json").read_bytes()
    destination = tmp_path / "sample"
    result = _run("export-sample", "--release-root", root, "--release-id", formal.release_id,
                  "--manifest-sha256", formal.sha256, "--destination", destination,
                  "--security", STOCK, "--start", "2024-01-02", "--end", "2024-01-04",
                  "--types", "scheduled_facts", "membership", "bars_1d", "--membership-group",
                  "csi_index/000300", "--fact-kind", "distribution")
    assert (root / "CURRENT.json").read_bytes() == before
    assert result["counts"] == {"bars_1d": 2, "membership": {"csi_index/000300": 2},
                                "scheduled_facts": {"distribution": 2}}
    sample = MarketRelease(shutil.move(destination, tmp_path / "copied-to-air"))
    assert sample.release_id == result["binding"]["market_release"]["release_id"] == 2
    assert sample.manifest["sample"]["source_manifest_sha256"] == formal.sha256

    facts = sample.scheduled_facts()
    cutoff = "2024-01-04T10:29:59+08:00"
    kwargs = {"start": "2024-01-02", "end": "2024-01-31"}
    for cutoff, amount in ((cutoff, "1.20"), (revised, "1.25"),
                           ("2024-01-31T12:00:00+08:00", "1.25")):
        actual = facts.distribution_events(STOCK, as_of=cutoff, **kwargs)
        expected = formal.scheduled_facts().distribution_events(
            STOCK, start="2024-01-02", end="2024-01-04", as_of=cutoff)
        assert actual == expected and actual[0]["body"]["dividend_per_share"] == amount
    assert facts.financial_report(STOCK, "lrb", "2024-01-02", as_of=revised) is None

    reader = ReleasedMembership.from_release(sample)
    original = ReleasedMembership.from_release(formal)
    params = {"date": "2024-01-03", "as_of": after}
    selected = reader.snapshot("csi_index", "000300", **params)
    assert selected["members"] == original.snapshot("csi_index", "000300", **params)["members"]
    assert len(selected["members"]) == 2  # Do not truncate an index to sample symbols.
    assert selected["snapshot_sha256"] == original.snapshot("csi_index", "000300", **params)["snapshot_sha256"]
    assert reader.snapshot("csi_index", "000905", **params)["status"] == "missing"
    assert reader.snapshot("csi_index", "000300", date="2024-01-04", as_of=revised)["status"] == "failed"


def test_price_sample_keeps_overlay_evidence_calendar_st_and_prior_period_filing(tmp_path):
    from contextlib import closing
    import sqlite3

    from ashare_data.product.released_cmes_facts import ReleasedCmesFacts
    from ashare_data.storage.development_sample import export_sample
    from ashare_data.storage.market_release import ReleaseWriter
    from ashare_data.storage.scheduled_facts import publish, row

    root = _baseline(tmp_path)
    other = "000001.XSHE"  # Jan 4: formal ST snapshot contains only STOCK; other has a negative result.
    as_of = "2024-01-03T18:00:00+08:00"
    publish(root, [row("filing", other, "lrb", "2023-12-31", as_of, "sina", "0"*64,
                       {"source_revision_id": "first-disclosure"})])
    parent = MarketRelease(root)
    with parent.metadata() as src, ReleaseWriter(root, free_reserve_bytes=0) as writer:
        path = writer.work / "delta.sqlite3"
        with closing(sqlite3.connect(path)) as delta:
            for name in ("source_assets", "source_aliases", "data_batches", "batch_inputs", "release_daily_summary"):
                delta.execute(src.execute("SELECT sql FROM sqlite_master WHERE name=?", [name]).fetchone()[0])
            alias = list(src.execute("SELECT * FROM source_aliases WHERE instrument_id=? LIMIT 1",
                                     [parent.identifiers[other]]).fetchone())
            idx = [r[1] for r in src.execute("PRAGMA table_info(source_aliases)")].index("source_symbol")
            alias[idx] = "SAMPLE-DELTA-ALIAS"
            delta.execute("INSERT INTO source_aliases VALUES("+",".join("?" for _ in alias)+")", alias)
            delta.commit()
        body = dict(parent.manifest, daily_metadata_delta={"schema": "ad.daily-metadata-delta.v1",
                    "object": writer.object(path, "sqlite3")})
        writer.publish(body, expected_parent=parent.release_id, expected_parent_sha256=parent.sha256)
    result = export_sample(root, tmp_path / "sample", securities=[other],
                           start="2024-01-03", end="2024-01-03", types=["bars_1d"])
    assert result["context"]["previous_sessions"] == 1 and result["context"]["next_session"] == "2024-01-04"
    restored = MarketRelease(tmp_path / "sample")
    with restored.metadata() as db:
        assert db.execute("SELECT count(*) FROM source_aliases WHERE source_symbol='SAMPLE-DELTA-ALIAS'").fetchone()[0] == 1
    assert set(restored.identifiers) == {other}
    assert ReleasedCmesFacts(restored).st_status(other, "2024-01-04")["value"] is False
    facts = restored.scheduled_facts()
    assert facts.financial_report(other, "lrb", "2023-12-31", as_of=as_of)["body"]["source_revision_id"] == "first-disclosure"
    assert facts.financial_report(other, "lrb", "2023-12-31", as_of="2024-01-03T17:00:00+08:00") is None
