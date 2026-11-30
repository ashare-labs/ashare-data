"""Real SQLite and MarketRelease publication, without access to the live Mini."""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
import sqlite3

import pytest

from ashare_data.cli import daily_increment as daily_cli
from ashare_data.core.model import DataError
from ashare_data.market import increment_schedule
from ashare_data.storage import daily_metadata, increment_release
from ashare_data.storage.daily_increment import IncrementStore, initialize
from ashare_data.storage.market_release import MarketRelease, ReleaseWriter, atomic_write, canonical
from ashare_data.storage.offline_market import offline_dropbox

from test_cmes_increment_publish import _create_categorized_cmes_baseline
from test_daily_increment import config
from test_native_macro_release import bundle, publish
from test_offline_market import _daily


def _layer(parent, *, collision=False):
    with ReleaseWriter(parent.root, free_reserve_bytes=0) as writer:
        delta = writer.work / "r63-overlay.sqlite3"
        with parent.metadata() as source, closing(sqlite3.connect(delta)) as dest:
            for table in daily_metadata.TABLES:
                dest.execute(source.execute("SELECT sql FROM sqlite_master WHERE name=?", [table]).fetchone()[0])
            dest.execute("INSERT INTO source_assets VALUES('delta:asset','{}')")
            dest.execute("INSERT INTO source_aliases VALUES('delta:alias','v','code','symbol',1,NULL,NULL,'known','new')")
            dest.execute("INSERT INTO data_batches VALUES(40,'from-r63',?,'b','m','{}','p')", [parent.release_id + 1])
            dest.execute("INSERT INTO batch_inputs VALUES(40,'delta:asset')")
            dest.execute("INSERT INTO release_daily_summary VALUES(1,1,'cmes',7,'2026-10-20','2026-10-21')")
            dest.execute("INSERT INTO release_daily_summary VALUES(1,99,'side',1,'2026-10-19','2026-10-19')")
            if collision:
                dest.execute("INSERT INTO source_assets VALUES('cmes:base','collision')")
            dest.commit()
        manifest = dict(parent.manifest, daily_metadata_delta={
            "schema": daily_metadata.SCHEMA, "parent_sha256": parent.sha256,
            "object": writer.object(delta, "sqlite3"),
        })
        writer.publish(manifest, expected_parent=parent.release_id, expected_parent_sha256=parent.sha256,
                       verify_unchanged=False)
    return MarketRelease(parent.root)


def _block(parent):
    day = "2026-10-21"
    capture = "a" * 32
    observed = day + "T08:00:00+00:00"
    with ReleaseWriter(parent.root, free_reserve_bytes=0, categorized=True) as writer:
        path = writer.work / "block.json"
        atomic_write(path, canonical(dict(capture_id=capture, observed_at=observed, records=[
            dict(SECUCODE="600000.SH", TRADE_DATE=day + " 00:00:00",
                 DEAL_PRICE=25, DEAL_VOLUME=300000, DEAL_AMT=7500000, PREMIUM_RATIO=0,
                 source_trade_group="b" * 64, source_occurrence=1),
        ])))
        obj = writer.object(path, kind="json", table="events.eastmoney_block_trades")
        item = dict(data=obj, rows=1, first_date=day, last_date=day, capture_id=capture,
                    observed_at=observed, parent_sha256=parent.sha256, release_id=parent.release_id + 1)
        manifest = dict(parent.manifest, eastmoney_block_trades=[item])
        with pytest.raises(DataError) as error:
            writer.publish(manifest, expected_parent=parent.release_id, verify_unchanged=False)
        assert error.value.code == "BLOCK_APPEND"
        pointer = writer.publish(manifest, expected_parent=parent.release_id,
                                 expected_parent_sha256=parent.sha256, bound_parent=parent,
                                 verify_unchanged=False, block_trade_append=True)
    receipt = parent.root / "block-trade-admission" / (capture + ".json")
    receipt.parent.mkdir()
    atomic_write(receipt, canonical(dict(capture_id=capture, release_id=pointer["release_id"],
                                        sha256=pointer["sha256"], readback_at=day + "T10:00:00+00:00")))
    return MarketRelease(parent.root)


def _inbox(tmp_path):
    inbox = tmp_path / "inbox"
    _daily(inbox / "daily-lots-kcny" / "followup.csv", ("2026-10-22", "10.4"))
    return inbox


def test_consuming_layered_parent_with_offline_then_scheduled_publish(tmp_path, monkeypatch):
    root = tmp_path / "market"
    _create_categorized_cmes_baseline(root)
    base = MarketRelease(root)
    macro, candidate = publish(base, bundle(tmp_path / "native"), tmp_path / "macro-candidate")
    assert macro.manifest["metadata"] == base.manifest["metadata"]
    assert macro.manifest["native_macro_metadata"] != base.manifest["metadata"]
    admission = root / "native-macro-admission"
    admission.mkdir()
    atomic_write(admission / (candidate["bundle_id"] + ".json"), canonical(dict(
        schema="ad.native-macro-admission.v1", bundle_id=candidate["bundle_id"],
        candidate_id=candidate["candidate_id"], parent_sha256=base.sha256, release_id=macro.release_id,
        manifest_sha256=macro.sha256, readback_at="2026-10-31T20:00:00+00:00")))
    layered = _block(_layer(macro))
    clone = tmp_path / "candidate-clone"
    increment_release.clone_baseline(layered, clone)
    replica = MarketRelease(clone)
    assert replica.native_macro().point(174, "MAKE_INDEX", "2026-09-01")["value"] == 50
    assert replica.block_trades("600000.SH", "2026-10-21", "2026-10-21",
                                datetime(2026, 10, 21, 10, tzinfo=timezone.utc), 20)[0]["amount"] == 7500000

    with layered.metadata() as db:
        assert tuple(db.execute("SELECT MAX(batch_id) FROM data_batches").fetchone()) == (40,)
        assert tuple(db.execute("SELECT rows FROM release_daily_summary WHERE source='cmes'").fetchone()) == (7,)
    # Same base SQLite cannot poison the pooled connection for an earlier pinned release.
    with macro.metadata() as db:
        assert tuple(db.execute("SELECT MAX(batch_id) FROM data_batches").fetchone()) != (40,)

    inbox = _inbox(tmp_path)
    preview = offline_dropbox(root, inbox)
    assert preview["publication_blocked"] is None and preview["counts"]["would_add_rows"] == 1
    assert MarketRelease(root).receipt() == layered.receipt()
    monkeypatch.setattr(increment_release, "COMPACT_THRESHOLD_BYTES", 0)
    accepted = offline_dropbox(root, inbox, confirmed_import=preview["import_id"],
                               expected_parent=layered.sha256)
    assert accepted["added_rows"] == 1
    folded = MarketRelease(root)
    assert daily_metadata.CONTRACT not in folded.manifest
    assert folded.manifest["parent_manifest_sha256"] == layered.sha256
    for name in ("native_macro_sources", "native_macro_metadata", "eastmoney_block_trades",
                 "financial_reference_tables", "evidence"):
        assert folded.manifest[name] == layered.manifest[name]
    assert folded.native_macro().point(174, "MAKE_INDEX", "2026-09-01")["value"] == 50
    assert not folded.native_macro().strategy_records(
        174, "2026-07-01", "2026-09-01", received_by="2026-10-31T19:59:59+00:00")
    assert len(folded.native_macro().strategy_records(
        174, "2026-07-01", "2026-09-01", received_by="2026-10-31T20:00:00+00:00")) == 3
    assert not folded.block_trades("600000.SH", "2026-10-21", "2026-10-21",
                                   datetime(2026, 10, 21, 9, tzinfo=timezone.utc), 20)
    assert folded.block_trades("600000.SH", "2026-10-21", "2026-10-21",
                               datetime(2026, 10, 21, 10, tzinfo=timezone.utc), 20)[0]["amount"] == 7500000
    with folded.metadata() as db:
        assert tuple(db.execute("SELECT * FROM batch_inputs WHERE batch_id=40").fetchone()) == (40, "delta:asset")
        assert db.execute("SELECT 1 FROM source_assets WHERE asset_id='delta:asset'").fetchone()
        assert db.execute("SELECT 1 FROM source_aliases WHERE alias_id='delta:alias'").fetchone()
        assert db.execute("SELECT 'side' FROM release_daily_summary WHERE series_id=99").fetchone()
        assert db.execute("SELECT first,last FROM release_daily_summary WHERE source='release-selected'").fetchone()[1] == "2026-10-22"
        assert db.execute("SELECT 1 FROM release_contracts WHERE name='retained_cmes_staging_metadata'").fetchone()
    assert folded.read("bars_1d", "600000.XSHG", "2026-10-22", "2026-10-22")[0]["batch_id"] == 41

    updater = initialize(tmp_path / "updater", dict(config(),
                        base_release={"root": str(root), "mode": "current"}))
    # Keep the cutoff below the compacted file size across two *changed* daily
    # publications through the actual scheduled CLI. The inputs below are already
    # collected, so the scheduler need not queue additional network requests.
    def unexpected_compaction(*_):
        pytest.fail("already compacted parent re-entered the row-by-row staging rebuild")

    monkeypatch.setattr(increment_release, "_compact_parent_tables", unexpected_compaction)
    monkeypatch.setattr(increment_schedule, "due_plan",
                        lambda store: dict(days=[], benchmark_days=[], latest_ready_day=None))
    report = tmp_path / "scheduled.json"
    stock = "600000.XSHG"
    for day, batch_id in (("2026-10-23", 42), ("2026-10-26", 43)):
        asset = "next-asset-" + day
        with closing(IncrementStore(updater)) as store, store.db:
            store.plan(day, [{"security": stock, "name": "test", "source": "fixture"}])
            store.capture({"sha256": asset, "path": "fixture", "source": "sohu"})
            store.observe("sohu", "1d", stock, day, dict(
                open_price="10", high_price="11", low_price="9", close_price="10.45",
                volume_shares=100, turnover_cny="1045"), asset, 1, day + "T12:00:00Z")
            for kind in ("daily", "minute", "factor"):
                store.finish(day, stock, kind)
        assert daily_cli.main(["run", "--due", "--root", str(updater),
                               "--publish-if-mounted", "--run-report", str(report)]) == 0
        daily = json.loads(report.read_bytes())
        assert daily["status"] == "succeeded" and daily["published_days"] == [day]
        newest = MarketRelease(root)
        row = newest.read("bars_1d", stock, day, day)[0]
        assert (row["close_price"], row["batch_id"]) == (Decimal("10.45"), batch_id)
        with newest.metadata() as db:
            assert db.execute("SELECT 1 FROM data_batches WHERE batch_id=40").fetchone()
        with folded.metadata() as db:
            assert not db.execute("SELECT 1 FROM data_batches WHERE batch_id=?", (batch_id,)).fetchone()
    with MarketRelease(root, layered.release_id).metadata() as db:
        assert db.execute("SELECT 1 FROM data_batches WHERE batch_id=40").fetchone()
        assert db.execute("SELECT 1 FROM data_batches WHERE batch_id=41").fetchone() is None


def test_overlay_conflict_keeps_current_and_frozen_files_unchanged(tmp_path):
    root = tmp_path / "market"
    _create_categorized_cmes_baseline(root)
    layered = _layer(MarketRelease(root), collision=True)
    before = (root / "CURRENT.json").read_bytes()
    inbox = _inbox(tmp_path)
    preview = offline_dropbox(root, inbox)
    with pytest.raises(DataError) as error:
        offline_dropbox(root, inbox, confirmed_import=preview["import_id"], expected_parent=layered.sha256)
    assert error.value.code == "DAILY_METADATA_OVERLAP"
    assert (root / "CURRENT.json").read_bytes() == before
    assert not (root / "releases" / f"{layered.release_id + 1:08d}.json").exists()


def test_large_release_cache_retains_only_new_current_and_publish_reuses_parse(tmp_path, monkeypatch):
    import json

    from ashare_data.storage import market_release as market

    root = tmp_path / "small"
    _create_categorized_cmes_baseline(root)
    small = MarketRelease(root)
    layered = _layer(small)
    keys = [k for k in market._parsed_release_cache if k[0].parent == root / "releases"]
    assert {k[-1] for k in keys} == {small.release_id, layered.release_id}

    root = tmp_path / "large"
    _create_categorized_cmes_baseline(root)
    monkeypatch.setattr(market, "_PARSED_LARGE_MANIFEST_BYTES", 128)
    parent = MarketRelease(root)
    loads = json.loads
    decoded = []

    def track_loads(data, *args, **kwargs):
        result = loads(data, *args, **kwargs)
        if isinstance(result, dict) and "metadata" in result and "files" in result:
            decoded.append(result["release_id"])
        return result

    monkeypatch.setattr(market.json, "loads", track_loads)
    with ReleaseWriter(root, free_reserve_bytes=0, categorized=True) as writer:
        writer.publish(parent.manifest, expected_parent=parent.release_id,
                       expected_parent_sha256=parent.sha256, verify_unchanged=False)
    assert decoded == []
    monkeypatch.undo()

    # Reenable the test limit while keeping other module state untouched.
    monkeypatch.setattr(market, "_PARSED_LARGE_MANIFEST_BYTES", 128)
    newest = MarketRelease(root)
    assert MarketRelease(root, parent.release_id).sha256 == parent.sha256
    keys = [k for k in market._parsed_release_cache if k[0].parent == root / "releases"]
    assert {k[-1] for k in keys} == {newest.release_id}
