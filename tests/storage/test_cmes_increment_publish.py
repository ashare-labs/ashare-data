"""End-to-end verification of categorized CMES MarketRelease backfill, gap policy, and auto-publish."""

import csv
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

from ashare_data.cli.daily_increment import main as daily_cli
from ashare_data.financials import tables as fin_tables
from ashare_data.market.daily_increment import mark_baseline_covered, supplement_cmes_raw
from ashare_data.market.increment import DEFAULT_MINUTE_WINDOW, normalize_values
from ashare_data.market.increment_schedule import due_plan
from ashare_data.product.market_release import ReleasedDailyProduct, minute_prices
from ashare_data.product.released_cmes_facts import ReleasedCmesFacts
from ashare_data.providers.daily_sources import session_labels
from ashare_data.storage.daily_increment import IncrementStore, initialize
from ashare_data.storage.financial_release import table_set_hash
from ashare_data.storage.increment_release import publish_increment
from ashare_data.storage.local_daily import SCHEMA as LOCAL_SCHEMA
from ashare_data.storage.market_release import (
    MarketRelease,
    ReleaseWriter,
    atomic_write,
    canonical,
    connection,
)


def _create_categorized_cmes_baseline(root: Path, *, include_early_1m: bool = True):
    """Build a categorized CMES release matching production R46 6-col/8-col/7-col schema."""
    root.mkdir(parents=True, exist_ok=True)
    atomic_write(
        root / "CATALOG.json",
        canonical({"schema": "ad-cmes-catalog.v1", "layout": "category", "source": "cmes"}),
    )
    with ReleaseWriter(root, free_reserve_bytes=0, categorized=True) as writer:
        meta_path = writer.work / "cmes-meta.sqlite3"
        with closing(sqlite3.connect(meta_path)) as db:
            db.executescript(LOCAL_SCHEMA)
            db.executescript(
                """
                CREATE TABLE release_instruments(instrument_id INTEGER PRIMARY KEY,security TEXT UNIQUE,
                 name TEXT,identity_status TEXT,venue_id TEXT,asset_class TEXT);
                CREATE TABLE release_identifiers(identifier_id TEXT PRIMARY KEY,security TEXT NOT NULL,
                 instrument_id INTEGER NOT NULL,namespace TEXT NOT NULL,valid_from TEXT,valid_to TEXT,
                 validity_precision TEXT NOT NULL,source_version TEXT NOT NULL);
                CREATE TABLE source_assets(asset_id TEXT PRIMARY KEY,body TEXT);
                CREATE TABLE source_aliases(alias_id TEXT PRIMARY KEY,source_version TEXT NOT NULL,
                 source_identifier TEXT NOT NULL,namespace TEXT NOT NULL,instrument_id INTEGER NOT NULL,
                 valid_from TEXT,valid_to TEXT,validity_precision TEXT NOT NULL,interpretation TEXT NOT NULL);
                CREATE TABLE series_contracts(series_id INTEGER PRIMARY KEY,body TEXT);
                CREATE TABLE release_contracts(name TEXT PRIMARY KEY,body TEXT);
                CREATE TABLE data_batches(batch_id INTEGER PRIMARY KEY,batch_key TEXT,release_id INTEGER,
                 builder_sha256 TEXT,mapping_sha256 TEXT,body TEXT,parser_sha256 TEXT);
                CREATE TABLE batch_inputs(batch_id INTEGER,asset_id TEXT,PRIMARY KEY(batch_id,asset_id));
                CREATE TABLE release_daily_summary(instrument_id INTEGER,series_id INTEGER,source TEXT,
                 rows INTEGER,first TEXT,last TEXT,PRIMARY KEY(instrument_id,series_id,source));
                CREATE TABLE cmes_calendar(venue TEXT,trade_date TEXT,is_open INTEGER,previous_date TEXT,
                 source_asset_id TEXT,source_member TEXT,source_row INTEGER,PRIMARY KEY(venue,trade_date));
                CREATE TABLE cmes_st(security TEXT,trade_date TEXT,name TEXT,status_type TEXT,status_name TEXT,
                 source_asset_id TEXT,source_member TEXT,source_row INTEGER,PRIMARY KEY(security,trade_date,status_type));
                CREATE TABLE cmes_rejections(source_asset_id TEXT,source_member TEXT,source_row INTEGER,
                 security TEXT,reason TEXT,native TEXT);
                CREATE TABLE cmes_business_selection(table_name TEXT,business_key TEXT,record_id TEXT,
                 value_sha256 TEXT,policy TEXT,conflict_count INTEGER NOT NULL DEFAULT 0,
                 PRIMARY KEY(table_name,business_key));
                CREATE TABLE cmes_business_conflicts(table_name TEXT,business_key TEXT,record_id TEXT,
                 reason TEXT,PRIMARY KEY(table_name,business_key,record_id));
                CREATE TABLE release_issuers(issuer_id TEXT PRIMARY KEY,source_namespace TEXT NOT NULL,
                 source_issuer_key TEXT NOT NULL,identity_status TEXT NOT NULL,body TEXT NOT NULL);
                CREATE TABLE release_issuer_instruments(relation_id TEXT PRIMARY KEY,issuer_id TEXT NOT NULL,
                 instrument_id INTEGER NOT NULL,relation_role TEXT NOT NULL,valid_from TEXT,valid_to TEXT,
                 identity_status TEXT NOT NULL,evidence_asset_id TEXT,body TEXT NOT NULL);
                """
            )
            db.execute(
                "INSERT INTO release_instruments VALUES(1,'600000.XSHG','浦发银行','cmes','XSHG','equity')"
            )
            db.execute(
                "INSERT INTO release_identifiers VALUES('id:1','600000.XSHG',1,'venue_equity_code',NULL,NULL,'unknown','cmes-v1')"
            )
            db.execute("INSERT INTO source_assets VALUES('cmes:base','{\"sha256\":\"base\"}')")
            db.execute("INSERT INTO data_batches VALUES(1,'cmes-import-1',1,'b','m','{}','p')")
            db.execute("INSERT INTO batch_inputs VALUES(1,'cmes:base')")
            db.execute("INSERT INTO calendar VALUES('2026-10-20','cmes',NULL)")
            db.execute("INSERT INTO calendar VALUES('2026-10-21','cmes',NULL)")
            db.execute(
                "INSERT INTO series_contracts VALUES(1,?)",
                (canonical({"source": "cmes", "table": "bars_1d", "price_basis": "raw"}).decode(),),
            )
            db.execute(
                "INSERT INTO series_contracts VALUES(7,?)",
                (
                    canonical(
                        {
                            "source": "cmes",
                            "table": "bars_1m",
                            "frequency_minutes": 1,
                            "price_basis": "raw",
                        }
                    ).decode(),
                ),
            )
            fin_set_sha = table_set_hash([])
            fin_contract = {
                "schema": fin_tables.VERSION,
                "table_names": sorted(fin_tables.TABLES),
                "candidate_ids": ["fin-c1"],
                "table_set_sha256": fin_set_sha,
            }
            db.execute(
                "INSERT INTO release_contracts VALUES('financial_reference_tables',?)",
                (canonical(fin_contract).decode(),),
            )
            db.execute(
                "INSERT INTO release_contracts VALUES('minute_selection',?)",
                (canonical({"sources": {"cmes": 7}, "canonical_series": [7]}).decode(),),
            )
            # Populate both consumer-used and non-consumer staging rows to test compaction.
            db.execute(
                "INSERT INTO cmes_business_selection VALUES('reference.cmes_company','{\"security\":\"600000.XSHG\"}','rec1','sha1','equal-values-collapse; conflict-retain-prior-accepted',0)"
            )
            db.execute(
                "INSERT INTO cmes_business_selection VALUES('valuation.cmes_daily','{\"k\":1}','rec2','sha2','equal-values-collapse; conflict-retain-prior-accepted',0)"
            )
            db.execute(
                "INSERT INTO cmes_rejections VALUES('cmes:base','m',1,'600000.XSHG','bad','{}')"
            )
            db.execute(
                "INSERT INTO release_daily_summary VALUES(1,1,'cmes',2,'2026-10-20','2026-10-21')"
            )
            db.commit()

        with closing(connection(writer.work / "spill", memory="256MB", threads=1)) as c:
            daily_sql = """
                SELECT 1::INTEGER AS series_id, 1::INTEGER AS instrument_id, d::DATE AS trade_date,
                10.0::DECIMAL(38,12) AS open_price, 10.5::DECIMAL(38,12) AS high_price,
                9.8::DECIMAL(38,12) AS low_price, 10.2::DECIMAL(38,12) AS close_price,
                1000::BIGINT AS volume_shares, 10200.0::DECIMAL(38,12) AS turnover_cny,
                '10.0'::VARCHAR AS preclose, 1::INTEGER AS batch_id, 'cmes'::VARCHAR AS "source",
                'cmes:base'::VARCHAR AS source_asset_id, 'SH.600000.csv'::VARCHAR AS source_member,
                1::BIGINT AS source_row, NULL::VARCHAR AS response_id, '2026-10-21T08:00:00+00:00'::VARCHAR AS observed_at,
                NULL::VARCHAR AS historical_available_at, NULL::VARCHAR AS tradestatus, NULL::VARCHAR AS is_st,
                'h1'::VARCHAR AS row_hash, 'h1'::VARCHAR AS source_locator_hash, 'SH.600000'::VARCHAR AS source_symbol
                FROM (VALUES ('2026-10-20'), ('2026-10-21')) t(d)
                ORDER BY trade_date
            """
            d_obj = writer.parquet(c, daily_sql, [], "cmes-1d", table="market.bars_1d")

            # Two non-overlapping date-scoped minute chunks for the same (bars_1m, series 7, instrument 1),
            # including 2026-10-22 and 2026-10-23 (ahead of bars_1d's 2026-10-21, just like real R46!).
            m1_days = (
                "('2026-10-20'), ('2026-10-21'), ('2026-10-22')"
                if include_early_1m
                else "('2026-10-22')"
            )
            slot_cte = """
                WITH slots(lbl) AS (
                    SELECT strftime(ts, '%H:%M:%S')
                    FROM generate_series(TIMESTAMP '2000-01-01 09:31:00', TIMESTAMP '2000-01-01 11:30:00', INTERVAL 1 MINUTE) g(ts)
                    UNION ALL
                    SELECT strftime(ts, '%H:%M:%S')
                    FROM generate_series(TIMESTAMP '2000-01-01 13:01:00', TIMESTAMP '2000-01-01 15:00:00', INTERVAL 1 MINUTE) g(ts)
                )
            """
            m1_sql = (
                slot_cte
                + f"""
                SELECT 7::INTEGER AS series_id, 1::INTEGER AS instrument_id, d::DATE AS trade_date,
                (d || ' ' || lbl || '+08:00')::TIMESTAMPTZ AS label_at,
                10.0::DECIMAL(38,12) AS open_price, 10.5::DECIMAL(38,12) AS high_price,
                9.8::DECIMAL(38,12) AS low_price, 10.2::DECIMAL(38,12) AS close_price,
                100::BIGINT AS volume_shares, 1020.0::DECIMAL(38,12) AS turnover_cny,
                NULL::VARCHAR AS preclose, 1::INTEGER AS batch_id, 'cmes'::VARCHAR AS "source",
                'cmes:base'::VARCHAR AS source_asset_id, 'm1.csv'::VARCHAR AS source_member,
                row_number() OVER (ORDER BY d, lbl)::BIGINT AS source_row,
                NULL::VARCHAR AS response_id, '2026-10-22T08:00:00+00:00'::VARCHAR AS observed_at,
                NULL::VARCHAR AS historical_available_at, NULL::VARCHAR AS tradestatus, NULL::VARCHAR AS is_st,
                md5(d || lbl)::VARCHAR AS row_hash, md5(d || lbl)::VARCHAR AS source_locator_hash, 'SH.600000'::VARCHAR AS source_symbol
                FROM (VALUES {m1_days}) t(d) CROSS JOIN slots
                ORDER BY trade_date, label_at
            """
            )
            m2_sql = (
                slot_cte
                + """
                SELECT 7::INTEGER AS series_id, 1::INTEGER AS instrument_id, DATE '2026-10-23' AS trade_date,
                ('2026-10-23 ' || lbl || '+08:00')::TIMESTAMPTZ AS label_at,
                10.0::DECIMAL(38,12) AS open_price, 10.5::DECIMAL(38,12) AS high_price,
                9.8::DECIMAL(38,12) AS low_price, 10.2::DECIMAL(38,12) AS close_price,
                100::BIGINT AS volume_shares, 1020.0::DECIMAL(38,12) AS turnover_cny,
                NULL::VARCHAR AS preclose, 1::INTEGER AS batch_id, 'cmes'::VARCHAR AS "source",
                'cmes:base'::VARCHAR AS source_asset_id, 'm1.csv'::VARCHAR AS source_member,
                row_number() OVER (ORDER BY lbl)::BIGINT AS source_row,
                NULL::VARCHAR AS response_id, '2026-10-23T08:00:00+00:00'::VARCHAR AS observed_at,
                NULL::VARCHAR AS historical_available_at, NULL::VARCHAR AS tradestatus, NULL::VARCHAR AS is_st,
                md5('2026-10-23' || lbl)::VARCHAR AS row_hash, md5('2026-10-23' || lbl)::VARCHAR AS source_locator_hash, 'SH.600000'::VARCHAR AS source_symbol
                FROM slots
                ORDER BY label_at
            """
            )
            m1_obj = writer.parquet(c, m1_sql, [], "cmes-1m-a", table="market.bars_1m")
            m2_obj = writer.parquet(c, m2_sql, [], "cmes-1m-b", table="market.bars_1m")

        m1_first = "2026-10-20" if include_early_1m else "2026-10-22"
        m1_rows = 3 * 240 if include_early_1m else 240
        files = [
            dict(
                d_obj,
                table="bars_1d",
                series_id=1,
                instrument_id=1,
                rows=2,
                first_date="2026-10-20",
                last_date="2026-10-21",
                scope_start="2026-10-20",
                scope_end="2026-10-21",
                duplicate_keys=0,
            ),
            dict(
                m1_obj,
                table="bars_1m",
                series_id=7,
                instrument_id=1,
                rows=m1_rows,
                first_date=m1_first,
                last_date="2026-10-22",
                scope_start=m1_first,
                scope_end="2026-10-22",
                duplicate_keys=0,
            ),
            dict(
                m2_obj,
                table="bars_1m",
                series_id=7,
                instrument_id=1,
                rows=240,
                first_date="2026-10-23",
                last_date="2026-10-23",
                scope_start="2026-10-23",
                scope_end="2026-10-23",
                duplicate_keys=0,
            ),
        ]
        added_total = 2 + m1_rows + 240
        manifest = {
            "metadata": writer.object(meta_path, "sqlite3"),
            "files": files,
            "input_dispositions": {"cmes:base": {"input_rows": added_total, "adopted": added_total}},
            "cmes": {"source": "cmes", "mapping_version": "cmes-v1", "mapping_sha256": "m"},
            "financial_reference_tables": fin_contract,
            "financial_table_validation": {"table_set_sha256": fin_set_sha},
        }
        return writer.publish(manifest, expected_parent=None)


def test_categorized_cmes_gap_catchup_raw_supplement_compaction_and_publish(tmp_path, monkeypatch):
    import ashare_data.storage.increment_release as inc_rel

    market_root = tmp_path / "cmes-market"
    _create_categorized_cmes_baseline(market_root)

    # Create a supplemental CMES raw 1m CSV for 2026-10-26 in packages/new_stock_minutes.
    cmes_raw = tmp_path / "cmes-raw"
    new_min_dir = cmes_raw / "packages" / "new_stock_minutes"
    new_min_dir.mkdir(parents=True)
    with (new_min_dir / "SH.600000.csv").open("w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows(
            [
                ["股票代码", "时间", "开盘价", "最高价", "最低价", "收盘价", "成交量", "成交额"],
                ["SH.600000", "2026-10-26 09:31:00", "10.3", "10.6", "10.2", "10.5", "200", "2100"],
            ]
        )

    inc_root = tmp_path / "updater"
    cfg = dict(
        sdk_path="unused",
        seed_directory=None,
        cmes_raw_root=str(cmes_raw),
        base_release={"root": str(market_root), "mode": "current"},
        minute_window=DEFAULT_MINUTE_WINDOW,
        interval=0,
        timeout=30,
        budget_bytes=10**9,
        free_reserve_bytes=0,
        ready_time="20:30",
        timezone="Asia/Shanghai",
        daily_sources=["baostock", "sohu"],
        retry_window_days=45,
    )
    initialize(inc_root, cfg)
    store = IncrementStore(inc_root)
    store.seed([])
    with store.db:
        for d, is_open in [
            ("2026-10-22", 1),
            ("2026-10-23", 1),
            ("2026-10-24", 0),
            ("2026-10-25", 0),
            ("2026-10-26", 1),
            ("2026-10-27", 1),
            ("2026-11-27", 1),
        ]:
            store.db.execute("INSERT INTO calendar VALUES(?,?,?)", (d, is_open, "baostock:test"))

    # 1. Verify due_plan discovers all open days after baseline bars_1d last_date (2026-10-21) even when scopes is empty!
    now = datetime(2026, 11, 27, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    plan = due_plan(store, now, fetch_calendar=False)
    assert plan["baseline_daily_last_date"] == "2026-10-21"
    assert plan["baseline_minute_last_date"] == "2026-10-23"
    assert plan["days"] == ["2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27", "2026-11-27"]

    # 2. Plan scopes for all 5 days plus a new Beijing security BJ.920001.
    members = [
        {"security": "600000.XSHG", "name": "浦发银行", "source": "sina_current_membership"},
        {"security": "BJ.920001", "name": "北证样本", "source": "sina_current_membership"},
    ]
    for d in plan["days"]:
        store.plan(d, members)
        mark_baseline_covered(store, d)

    # 2026-10-22 and 2026-10-23 minute jobs for 600000.XSHG are baseline_covered from CMES series 7!
    cov_22 = store.db.execute(
        "SELECT state FROM coverage WHERE day='2026-10-22' AND security='600000.XSHG' AND kind='minute'"
    ).fetchone()[0]
    assert cov_22 == "baseline_covered"

    # 3. Supplement from CMES raw packages fills 2026-10-26 1m for 600000.XSHG (1 bar -> partial, not complete!).
    sup = supplement_cmes_raw(store, plan["days"])
    assert sup["adopted_minute_rows"] == 1
    sup_cov = store.db.execute(
        "SELECT state FROM coverage WHERE day='2026-10-26' AND security='600000.XSHG' AND kind='minute'"
    ).fetchone()[0]
    assert sup_cov == "partial"

    # 4. Populate daily bars for all 5 days, window_expired on 2026-10-27, and Sina 1m on 2026-11-27.
    with store.db:
        store.capture({"sha256": "pub-asset", "path": "test", "source": "test"})
        for d in plan["days"]:
            for sec in ("600000.XSHG", "BJ.920001"):
                vals = normalize_values(
                    {
                        "open": "10.5",
                        "high": "11.0",
                        "low": "10.1",
                        "close": "10.8",
                        "volume": "500",
                        "amount": "5400",
                    }
                )
                store.observe("baostock", "1d", sec, d, vals, "pub-asset", 0, d + "T12:30:00+00:00")
                store.cover(d, sec, "daily", {"state": "complete", "observed_count": 1, "source": "baostock", "source_asset_id": "pub-asset"})
                store.finish(d, sec, "daily")
                store.cover(d, sec, "factor", {"state": "no_factor_event", "observed_count": 0, "source": "baostock", "source_asset_id": "pub-asset"})
                store.finish(d, sec, "factor")
        # Mark expired historical minute windows honestly (2026-10-22..2026-10-27 for BJ.920001, and 2026-10-27 for 600000.XSHG).
        for d in ("2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27"):
            for sec in ("600000.XSHG", "BJ.920001"):
                if store.db.execute(
                    "SELECT state FROM jobs WHERE day=? AND security=? AND kind='minute'", (d, sec)
                ).fetchone()[0] != "done":
                    store.cover(
                        d,
                        sec,
                        "minute",
                        {
                            "state": "window_expired",
                            "observed_count": 0,
                            "first_source_label": "2026-11-20 09:31:00",
                            "source_asset_id": "pub-asset",
                        },
                    )
                    store.finish(d, sec, "minute")
        # Recent day 2026-11-27 is inside Sina rolling window.
        for sec in ("600000.XSHG", "BJ.920001"):
            m_vals = normalize_values(
                {
                    "open": "10.8",
                    "high": "10.9",
                    "low": "10.7",
                    "close": "10.85",
                    "volume": "300",
                    "amount": "3255",
                }
            )
            m_vals["label_at"] = "2026-11-27T09:31:00+08:00"
            store.observe("sina", "1m", sec, "2026-11-27", m_vals, "pub-asset", 0, "2026-11-27T08:05:00+00:00")
            store.cover("2026-11-27", sec, "minute", {"state": "partial", "observed_count": 1, "source_asset_id": "pub-asset"})
            store.finish("2026-11-27", sec, "minute")
    store.close()

    # Force compaction path by lowering threshold in test.
    monkeypatch.setattr(inc_rel, "COMPACT_THRESHOLD_BYTES", 1)
    receipt = publish_increment(inc_root, compact_staging_metadata=True)
    assert receipt["release_id"] == 2 and not receipt["unchanged"]
    assert receipt["published_days"] == ["2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27", "2026-11-27"]
    gaps = receipt["gap_summary"]
    assert gaps["daily_completed_days"] == ["2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27", "2026-11-27"]
    assert gaps["minute_window_expired_days"]["2026-10-27"] == 2
    assert gaps["minute_captured_days"]["2026-11-27"] == {"partial": 2}

    # Idempotent rerun produces unchanged=True.
    again = publish_increment(inc_root)
    assert again["unchanged"] and again["release_id"] == 2

    # Verify ReleasedDailyProduct, minute_prices (series 7 + series 6), SQL view, and compacted metadata.
    rel = MarketRelease(market_root)
    binding = {"market_release": {"root": str(market_root), "release_id": 2, "manifest_sha256": rel.sha256}}
    prod = ReleasedDailyProduct(binding)
    daily_res = prod.prices(["600000.XSHG"], "2026-10-20", "2026-11-27")
    assert [r["date"] for r in daily_res["rows"]] == [
        "2026-10-20",
        "2026-10-21",
        "2026-10-22",
        "2026-10-23",
        "2026-10-26",
        "2026-10-27",
        "2026-11-27",
    ]
    assert not any(g["code"] == "EXPECTED_COVERAGE_UNKNOWN" for g in daily_res["gaps"])
    cat = prod.catalogue("600000")
    assert cat["securities"][0]["first_bar"] == "2026-10-20"
    assert cat["securities"][0]["last_bar"] == "2026-11-27"

    min_res = minute_prices(
        binding,
        "600000.XSHG",
        "2026-10-22T09:30:00+08:00",
        "2026-11-27T15:00:00+08:00",
    )
    by_day = {}
    for r in min_res["rows"]:
        by_day.setdefault(r["trade_date"], []).append((r["source"], r["series_id"], Decimal(r["close"])))
    assert sorted(by_day.keys()) == ["2026-10-22", "2026-10-23", "2026-10-26", "2026-11-27"]
    assert len(by_day["2026-10-22"]) == 240 and by_day["2026-10-22"][0][:2] == ("cmes", 7)
    assert len(by_day["2026-10-23"]) == 240 and by_day["2026-10-23"][0][:2] == ("cmes", 7)
    assert by_day["2026-10-26"] == [("cmes", 7, Decimal("10.5"))]
    assert by_day["2026-11-27"][0][:2] == ("sina", 6) and len(by_day["2026-11-27"]) == 1

    with closing(rel.sql(securities=["600000.XSHG", "BJ.920001"])) as sql_db:
        assert sql_db.execute("SELECT count(*) FROM market.bars_1d").fetchone()[0] == 12
        assert sql_db.execute("SELECT count(*) FROM market.bars_1m").fetchone()[0] == 4 * 240 + 3

    with rel.metadata() as mdb:
        # Consumer selection preserved; non-consumer staging & cmes_rejections compacted; parent metadata retained.
        assert mdb.execute("SELECT count(*) FROM cmes_rejections").fetchone()[0] == 0
        sel_tables = [r[0] for r in mdb.execute("SELECT DISTINCT table_name FROM cmes_business_selection")]
        assert sel_tables == ["reference.cmes_company"]
        retained = json.loads(
            mdb.execute("SELECT body FROM release_contracts WHERE name='retained_cmes_staging_metadata'").fetchone()[0]
        )
        assert retained["release_id"] == 1
    assert ReleasedCmesFacts(rel).listing_date("600000.XSHG")["reason"] == "company_table_missing"


def test_setup_and_runtime_upgrade_scripts(tmp_path):
    setup_path = Path(__file__).parents[2] / "scripts" / "setup_scheduled_collection.py"
    spec = importlib.util.spec_from_file_location("setup_sched", setup_path)
    setup_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup_mod)

    sdk = tmp_path / "baostock-sdk"
    sdk.mkdir()
    res = setup_mod.setup_collection(
        updater_root=tmp_path / "inc",
        sdk_path=sdk,
        release_root=tmp_path / "unmounted-market",
        market_python=sys.executable,
        output_plist_dir=tmp_path / "plists",
        cmes_raw_root=tmp_path / "cmes-raw",
        free_python=sys.executable,
        registry_profile=tmp_path / "reg.json",
        dispatcher_script=Path(__file__).parents[2] / "scripts" / "run_daily_update_registry.py",
        macro_config=tmp_path / "macro.json",
        monitor_config=tmp_path / "monitor.json",
    )
    assert set(res["plists"]) == {
        "market_close_capture",
        "market_evening_publish",
        "free_registry_dispatch",
        "macro_staging_handoff",
        "reference_membership",
        "scheduled_facts",
        "collection_monitor",
    }
    from plistlib import loads
    args = {name: loads(Path(path).read_bytes())["ProgramArguments"] for name, path in res["plists"].items()}
    assert "--run-report" in args["market_evening_publish"]
    assert args["reference_membership"][4:6] == ["membership", "run"]
    assert args["scheduled_facts"][4:6] == ["scheduled-facts", "run"]
    assert args["collection_monitor"][-1] == "--notify"
    assert res["benchmark_securities"] == ["000300.XSHG", "000905.XSHG"]
    assert res["installed_launch_agents"] == []
    # Unmounted publish-if-mounted stages cleanly without crashing.
    assert daily_cli(["publish", "--root", str(tmp_path / "inc"), "--if-mounted"]) == 0
    assert (tmp_path / "inc" / "pending-publish.json").is_file()


def test_upgrade_free_update_runtime_end_to_end(tmp_path, monkeypatch):
    import shutil

    upgrade_path = Path(__file__).parents[2] / "scripts" / "upgrade_free_update_runtime.py"
    spec = importlib.util.spec_from_file_location("upgrade_rt", upgrade_path)
    up = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(up)

    ws = tmp_path / "free-ws"
    bin_dir = ws / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    py_link = bin_dir / "python"
    py_link.symlink_to(sys.executable)
    site_dir = ws / ".venv" / "site-packages"
    pkg_dir = site_dir / "ashare_data"
    (pkg_dir / "providers" / "free_updates").mkdir(parents=True)
    pkg_init = pkg_dir / "__init__.py"
    pkg_init.write_text("__version__ = '0.10.0.dev100'\n")
    (pkg_dir / "providers" / "free_updates" / "free_update_budget.py").write_text("# budget\n")

    # Create a legacy .native-sdk-py312 directory with eltdx 3.0.3 that will be REMOVED after upgrade!
    old_sdk_site = ws / ".native-sdk-py312" / "lib" / "python3.12" / "site-packages"
    old_eltdx = old_sdk_site / "eltdx"
    old_eltdx.mkdir(parents=True)
    (old_eltdx / "__init__.py").write_text("__version__ = '3.0.3'\n")
    (old_eltdx / "client.py").write_text("class TdxClient: pass\n")
    old_dist = old_sdk_site / "eltdx-3.0.3.dist-info"
    old_dist.mkdir(parents=True)
    (old_dist / "METADATA").write_text("Metadata-Version: 2.1\nName: eltdx\nVersion: 3.0.3\n")
    old_sdk_files = {
        "__init__.py": up.sha(old_eltdx / "__init__.py"),
        "client.py": up.sha(old_eltdx / "client.py"),
    }
    old_sdk_sha = up.hashlib.sha256(
        json.dumps(old_sdk_files, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    old_sdk_manifest = ws / "evidence" / "eltdx-py312-fingerprint.json"
    old_sdk_manifest.parent.mkdir(parents=True)

    old_ws = "/old/air/free-source-updates"
    old_sdk_manifest.write_text(
        json.dumps(
            {
                "files": old_sdk_files,
                "package_root": f"{old_ws}/.native-sdk-py312/lib/python3.12/site-packages/eltdx",
                "python": f"{old_ws}/.native-sdk-py312/bin/python",
                "sdk_sha256": old_sdk_sha,
                "version": "3.12.13",
            }
        )
    )

    from ashare_data.providers.free_updates import implementation_identity
    from ashare_data.providers.free_updates.supplemental_updates import ROWS as SUP_ROWS

    monkeypatch.setattr(up, "_site_packages_dir", lambda python_bin: site_dir)
    monkeypatch.setattr(up, "_has_eltdx", lambda python_bin: (site_dir / "eltdx").is_dir())

    def _mock_verify(python_bin, *, require_eltdx=False):
        info = {
            "origin": str(pkg_init),
            "implementation_sha256": implementation_identity(),
            "python_version": "3.12.13",
        }
        if require_eltdx:
            eroot = site_dir / "eltdx"
            assert eroot.is_dir(), "eltdx was not seeded into unified venv"
            efiles = {
                str(p.relative_to(eroot)): up.sha(p)
                for p in sorted(eroot.rglob("*"))
                if p.is_file() and p.suffix in {".py", ".so", ".pyd"}
            }
            esha = up.hashlib.sha256(
                json.dumps(efiles, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            info["eltdx"] = {
                "package_root": str(eroot),
                "files": efiles,
                "sdk_sha256": esha,
                "version": "3.12.13",
            }
        return info

    monkeypatch.setattr(up, "verify_interpreter", _mock_verify)

    prof_path = ws / "profiles" / "native-py312.json"
    prof_path.parent.mkdir(parents=True)
    prof_path.write_text(
        json.dumps(
            {
                "schema": "ad.security-update-batch.v1",
                "root": f"{old_ws}/observations/native",
                "max_jobs": 1,
                "workers": 1,
                "attempts_per_day": 1,
                "rows": [205],
                "instruments": [{"asset_type": "stock", "symbol": "sh600000"}],
                "tdx": {
                    "host": "116.205.183.150:7709",
                    "sdk_python": f"{old_ws}/.native-sdk-py312/bin/python",
                    "sdk_sha256": old_sdk_sha,
                },
            }
        )
    )
    sup_idx_path = ws / "profiles" / "sup-index.json"
    sup_idx_path.write_text(
        json.dumps(
            {
                "manual_snapshot_queries": [
                    {
                        "argv": [f"{old_ws}/.manual-source-runtime-dev85/bin/python", "-I"],
                        "command": f"{old_ws}/.manual-source-runtime-dev85/bin/python -I -m ashare_data",
                        "function": "index_stock_cons_csindex",
                        "snapshot": f"{old_ws}/observations/snap1",
                    }
                ]
            }
        )
    )
    sup_prof_path = ws / "profiles" / "supplemental.json"
    sup_prof_path.write_text(
        json.dumps(
            {
                "schema": "ad.supplemental-19-batch.v1",
                "root": f"{old_ws}/observations/sup",
                "workers": 1,
                "attempts_per_day": 2,
                "max_jobs": 10,
                "csi_indices": ["000300"],
                "topic_securities": ["sh600000"],
                "source_index": f"{old_ws}/profiles/sup-index.json",
                "source_index_sha256": "stale",
                "source_roots": [f"{old_ws}/observations/native"],
            }
        )
    )
    reg_path = ws / "daily-registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "schema": "ad.daily-update-registry.v2",
                "isolated_workspace": old_ws,
                "root": f"{old_ws}/state",
                "dispatcher_sha256": "stale",
                "chunks_per_run": 100,
                "seconds_per_run": 600,
                "http_requests_per_day": 100,
                "response_bytes_per_day": 10000000,
                "minimum_free_bytes": 1,
                "between_chunks_seconds": 0,
                "child_jobs": 2,
                "workers": 2,
                "budget_scope": "observation_store",
                "enforce_request_admission": True,
                "items": [
                    {
                        "id": "native-py312",
                        "kind": "securities",
                        "frequency": "daily",
                        "sources": ["116.205.183.150"],
                        "rows": [205],
                        "native_sdk_manifest": f"{old_ws}/evidence/eltdx-py312-fingerprint.json",
                        "native_sdk_manifest_sha256": "stale",
                        "profile": f"{old_ws}/profiles/native-py312.json",
                        "profile_sha256": "stale",
                        "runtime_manifest": f"{old_ws}/old-manifest.json",
                        "runtime_manifest_sha256": "stale",
                        "observation_root": f"{old_ws}/observations/native",
                        "child_timeout_seconds": 60,
                    },
                    {
                        "id": "supplemental-19",
                        "kind": "supplemental",
                        "acceptance_batch": "second",
                        "frequency": "daily",
                        "sources": ["sina"],
                        "rows": sorted(SUP_ROWS),
                        "profile": f"{old_ws}/profiles/supplemental.json",
                        "profile_sha256": "stale",
                        "runtime_manifest": f"{old_ws}/old-manifest.json",
                        "runtime_manifest_sha256": "stale",
                        "observation_root": f"{old_ws}/observations/sup",
                        "child_timeout_seconds": 60,
                    },
                ],
            }
        )
    )
    macro_obs = ws / "macro-obs"
    macro_obs.mkdir(parents=True)
    (macro_obs / "verification.json").write_text(json.dumps({"implementation_sha256": "stale"}))
    macro_cfg = ws / "macro-config.json"
    macro_cfg.write_text(
        json.dumps({"schema": "ad.free-update-schedule.v1", "root": f"{old_ws}/macro-obs", "rows": [174]})
    )

    done = up.upgrade_workspace(
        ws, registry_path=reg_path, python_bin=py_link, macro_configs=[macro_cfg], execute=True
    )
    assert done["registry_verified"] is True
    assert done["seeded_eltdx_to"] == str(site_dir / "eltdx")

    # CRITICAL: completely remove the legacy .native-sdk-py312 directory and verify the unified
    # dispatcher still passes checked() and executes!
    shutil.rmtree(ws / ".native-sdk-py312")
    disp_spec = importlib.util.spec_from_file_location("disp_mod", done["dispatcher_path"])
    disp = importlib.util.module_from_spec(disp_spec)
    disp_spec.loader.exec_module(disp)
    disp.checked(reg_path)
    run_res = disp.run(
        reg_path,
        execute=True,
        runner=lambda item, day, jobs, out: {"complete": True, "settled": True},
        usage_reader=lambda *a: {"requests": 0, "response_bytes": 0},
    )
    assert run_res["health"]["complete_count"] == 2


def test_legacy_migration_multiday_cmes_scan_partial_grid_and_earlier_gap_backfill(tmp_path):
    """End-to-end acceptance workflow: Old Config Migration -> Multi-day Gap Backfill -> Publish -> Readback."""
    setup_path = Path(__file__).parents[2] / "scripts" / "setup_scheduled_collection.py"
    spec = importlib.util.spec_from_file_location("setup_sched2", setup_path)
    setup_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup_mod)

    # Build a categorized CMES baseline that has 2026-10-20 & 2026-10-23 (with a 1m GAP on 2026-10-20 & 2026-10-21!).
    market_root = tmp_path / "cmes-market"
    _create_categorized_cmes_baseline(market_root, include_early_1m=False)
    # Add 2026-10-23 to bars_1d in R2 first, AND publish a later day 2026-11-25 & 2026-11-27 (missing 2026-11-26!).
    inc_root = tmp_path / "updater"
    stale_sdk = tmp_path / "stale-sdk"
    stale_sdk.mkdir()
    real_sdk = tmp_path / "real-sdk"
    real_sdk.mkdir()

    # Step 1: Initialize updater with STALE old paths & tiny retry window (simulating un-migrated Air config).
    daily_cli(
        [
            "init",
            "--root",
            str(inc_root),
            "--sdk-path",
            str(stale_sdk),
            "--release-root",
            str(tmp_path / "old-nonexistent-market"),
            "--retry-window-days",
            "5",
        ]
    )
    cmes_raw = tmp_path / "cmes-raw"
    # Multi-day CMES 1m file under packages/a_stock_1min/by-year/2026/SH.600000.csv:
    # - 2026-10-21 has ONLY 1 minute bar (must be marked 'partial', NOT 'complete'!)
    # - 2026-10-26 has ALL 240 regular session minute bars (must be marked 'complete', and NOT skipped by cache!)
    by_year_dir = cmes_raw / "packages" / "a_stock_1min" / "by-year" / "2026"
    by_year_dir.mkdir(parents=True)
    rows_csv = [["股票代码", "时间", "开盘价", "最高价", "最低价", "收盘价", "成交量", "成交额"]]
    rows_csv.append(["SH.600000", "2026-10-21 09:31:00", "10.1", "10.2", "10.0", "10.15", "100", "1015"])
    for lbl in sorted(session_labels("2026-10-26")):
        rows_csv.append(["SH.600000", lbl, "10.3", "10.5", "10.2", "10.4", "100", "1040"])
    with (by_year_dir / "SH.600000.csv").open("w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows(rows_csv)

    # Migrate existing updater directory via setup_collection: must persist new paths & retry_window_days=60!
    migrated = setup_mod.setup_collection(
        updater_root=inc_root,
        sdk_path=real_sdk,
        release_root=market_root,
        cmes_raw_root=cmes_raw,
        retry_window_days=60,
        market_python=sys.executable,
        output_plist_dir=tmp_path / "plists",
    )
    assert migrated["rebound_existing_root"] is True
    assert migrated["release_root"] == str(market_root.resolve())
    assert migrated["cmes_raw_root"] == str(cmes_raw.resolve())
    assert migrated["retry_window_days"] == 60
    persisted_cfg = json.loads((inc_root / "CONFIG.json").read_bytes())
    assert persisted_cfg["base_release"] == {"root": str(market_root.resolve()), "mode": "current"}
    assert persisted_cfg["cmes_raw_root"] == str(cmes_raw.resolve())
    assert persisted_cfg["retry_window_days"] == 60
    assert (inc_root / "config-relocations.jsonl").is_file()

    # Step 2: Publish LATER days (2026-11-25 and 2026-11-27) FIRST as R2, leaving earlier gaps!
    store = IncrementStore(inc_root)
    store.seed([])
    with store.db:
        for d in ("2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26", "2026-11-25", "2026-11-26", "2026-11-27"):
            store.db.execute("INSERT OR REPLACE INTO calendar VALUES(?,1,'test')", (d,))
        store.capture({"sha256": "later-asset", "path": "later", "source": "test"})
    member = [{"security": "600000.XSHG", "name": "浦发银行", "source": "sina"}]
    for d in ("2026-11-25", "2026-11-27"):
        store.plan(d, member)
        with store.db:
            vals = normalize_values({"open": "11", "high": "11.5", "low": "10.8", "close": "11.2", "volume": "500", "amount": "5600"})
            store.observe("baostock", "1d", "600000.XSHG", d, vals, "later-asset", 0, d + "T12:00:00+00:00")
            store.cover(d, "600000.XSHG", "daily", {"state": "complete", "observed_count": 1, "source": "baostock", "source_asset_id": "later-asset"})
            store.finish(d, "600000.XSHG", "daily")
            for s_idx, lbl in enumerate(sorted(session_labels(d))):
                mvals = dict(vals, label_at=lbl.replace(" ", "T") + "+08:00")
                store.observe("sina", "1m", "600000.XSHG", d, mvals, "later-asset", s_idx + 1, d + "T08:00:00+00:00")
            store.cover(d, "600000.XSHG", "minute", {"state": "complete", "observed_count": 240, "source_asset_id": "later-asset"})
            store.finish(d, "600000.XSHG", "minute")
            store.cover(d, "600000.XSHG", "factor", {"state": "no_factor_event", "observed_count": 0, "source": "baostock", "source_asset_id": "later-asset"})
            store.finish(d, "600000.XSHG", "factor")
    store.close()
    r2 = publish_increment(inc_root)
    assert r2["release_id"] == 2 and r2["published_days"] == ["2026-11-25", "2026-11-27"]

    # Step 3: Now run due_plan! Even though 2026-11-27 is already published in R2, due_plan MUST find
    # all earlier gap days (2026-10-20 & 2026-10-21 lack 1m; 2026-10-22 & 2026-10-23 lack 1d; 2026-10-26 & 2026-11-26 lack both)!
    store = IncrementStore(inc_root)
    plan = due_plan(store, datetime(2026, 11, 27, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai")), fetch_calendar=False)
    assert set(plan["days"]) == {"2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26", "2026-11-26"}

    # Plan & check mark_baseline_covered day-by-day, AND test multi-day CMES scan day-by-day!
    store.plan("2026-10-21", member)
    mark_baseline_covered(store, "2026-10-21")
    # 2026-10-21 has 1d in R1, so daily IS baseline_covered, whereas minute is NOT in R1/R2 -> still pending!
    assert not store.pending("2026-10-21", "daily")
    assert len(store.pending("2026-10-21", "minute")) == 1

    # Day 1 CMES scan (2026-10-21 only): adopts 1 bar, marks 'partial' (NOT 'complete'!).
    sup_day1 = supplement_cmes_raw(store, ["2026-10-21"])
    assert sup_day1["adopted_minute_rows"] == 1
    cov_1021 = store.db.execute(
        "SELECT state FROM coverage WHERE day='2026-10-21' AND security='600000.XSHG' AND kind='minute'"
    ).fetchone()[0]
    assert cov_1021 == "partial"
    assert store.report("2026-10-21")["all_requested_data_complete"] is False

    # Day 2 CMES scan (2026-10-26, from the SAME file SH.600000.csv!): MUST NOT be skipped by scan cache,
    # adopts all 240 bars, and marks 'complete'!
    store.plan("2026-10-26", member)
    mark_baseline_covered(store, "2026-10-26")
    assert len(store.pending("2026-10-26", "daily")) == 1
    assert len(store.pending("2026-10-26", "minute")) == 1
    sup_day2 = supplement_cmes_raw(store, ["2026-10-26"])
    assert sup_day2["adopted_minute_rows"] == 240
    cov_1026 = store.db.execute(
        "SELECT state FROM coverage WHERE day='2026-10-26' AND security='600000.XSHG' AND kind='minute'"
    ).fetchone()[0]
    assert cov_1026 == "complete"

    # Also backfill 2026-11-26 Sina 1m (which falls STRICTLY INSIDE R2's 2026-11-25..2026-11-27 descriptor!)
    store.plan("2026-11-26", member)
    mark_baseline_covered(store, "2026-11-26")
    with store.db:
        vals = normalize_values({"open": "11.1", "high": "11.4", "low": "11.0", "close": "11.3", "volume": "600", "amount": "6780"})
        for d in ("2026-10-26", "2026-11-26"):
            store.observe("baostock", "1d", "600000.XSHG", d, vals, "later-asset", 0, d + "T12:00:00+00:00")
            store.cover(d, "600000.XSHG", "daily", {"state": "complete", "observed_count": 1, "source": "baostock", "source_asset_id": "later-asset"})
            store.finish(d, "600000.XSHG", "daily")
        for d in ("2026-10-21", "2026-10-26", "2026-11-26"):
            store.cover(d, "600000.XSHG", "factor", {"state": "no_factor_event", "observed_count": 0, "source": "baostock", "source_asset_id": "later-asset"})
            store.finish(d, "600000.XSHG", "factor")
        mvals_26 = dict(vals, label_at="2026-11-26T14:55:00+08:00")
        store.observe("sina", "1m", "600000.XSHG", "2026-11-26", mvals_26, "later-asset", 0, "2026-11-26T08:00:00+00:00")
        store.cover("2026-11-26", "600000.XSHG", "minute", {"state": "partial", "observed_count": 1, "source_asset_id": "later-asset"})
        store.finish("2026-11-26", "600000.XSHG", "minute")
    store.close()

    # Step 4: Publish R3 and verify ALL backfilled earlier/mid-range bars are in the formal release!
    r3 = publish_increment(inc_root)
    assert r3["release_id"] == 3
    assert r3["adopted_days_by_table"]["bars_1m"] == ["2026-10-21", "2026-10-26", "2026-11-26"]
    assert r3["adopted_days_by_table"]["bars_1d"] == ["2026-10-26", "2026-11-26"]

    # Step 5: Downstream consumer readback verification!
    rel3 = MarketRelease(market_root)
    binding = {"market_release": {"root": str(market_root), "release_id": 3, "manifest_sha256": rel3.sha256}}
    daily_read = ReleasedDailyProduct(binding).prices(["600000.XSHG"], "2026-10-20", "2026-11-27")
    assert [r["date"] for r in daily_read["rows"]] == [
        "2026-10-20",
        "2026-10-21",
        "2026-10-26",
        "2026-11-25",
        "2026-11-26",
        "2026-11-27",
    ]
    min_read = minute_prices(binding, "600000.XSHG", "2026-10-21T09:30:00+08:00", "2026-11-27T15:00:00+08:00")
    by_day_min = {}
    for row in min_read["rows"]:
        by_day_min.setdefault(row["trade_date"], []).append((row["source"], row["series_id"], Decimal(row["close"])))
    assert sorted(by_day_min.keys()) == [
        "2026-10-21",
        "2026-10-22",
        "2026-10-23",
        "2026-10-26",
        "2026-11-25",
        "2026-11-26",
        "2026-11-27",
    ]
    assert len(by_day_min["2026-10-21"]) == 1 and by_day_min["2026-10-21"][0] == ("cmes", 7, Decimal("10.15"))
    assert len(by_day_min["2026-10-26"]) == 240 and by_day_min["2026-10-26"][0][:2] == ("cmes", 7)
    assert len(by_day_min["2026-11-26"]) == 1 and by_day_min["2026-11-26"][0] == ("sina", 6, Decimal("11.3"))
    assert len(by_day_min["2026-11-25"]) == 240 and len(by_day_min["2026-11-27"]) == 240


def test_5200_stocks_5_missing_middle_and_trailing_day_triggers_per_stock_backfill(tmp_path):
    """Verify 5,200 stocks with only 5 missing on a middle day (99.9% covered, zero old gap metadata)
    is selected by due_plan, only the 5 missing stocks stay pending, and publishing closes the gap.
    """
    market_root = tmp_path / "market-5200"
    market_root.mkdir(parents=True)
    atomic_write(market_root / "CATALOG.json", canonical({"schema": "cmes-catalog.v1"}))

    n_stocks = 5200
    missing_iids = {10, 500, 1500, 3500, 5199}
    securities = [
        (iid, f"{600000 + iid:06d}.XSHG" if iid <= 2600 else f"{iid - 2600:06d}.XSHE")
        for iid in range(1, n_stocks + 1)
    ]

    with ReleaseWriter(market_root, budget_bytes=2 * 1024**3, free_reserve_bytes=0, categorized=True) as writer:
        meta_path = writer.work / "meta-5200.sqlite3"
        with sqlite3.connect(meta_path) as db:
            db.executescript(
                """
                CREATE TABLE release_instruments(instrument_id INTEGER PRIMARY KEY,security TEXT,name TEXT,status TEXT,venue TEXT,asset_class TEXT);
                CREATE TABLE release_identifiers(identifier_id TEXT PRIMARY KEY,security TEXT,instrument_id INTEGER,scheme TEXT,valid_from TEXT,valid_to TEXT,validity_status TEXT,source_version TEXT);
                CREATE TABLE source_assets(asset_id TEXT PRIMARY KEY,body TEXT);
                CREATE TABLE data_batches(batch_id INTEGER PRIMARY KEY,batch_key TEXT,release_id INTEGER,builder_sha256 TEXT,mapping_sha256 TEXT,body TEXT,parser_sha256 TEXT);
                CREATE TABLE batch_inputs(batch_id INTEGER,asset_id TEXT);
                CREATE TABLE calendar(date TEXT PRIMARY KEY,source TEXT,is_open INTEGER);
                CREATE TABLE series_contracts(series_id INTEGER PRIMARY KEY,body TEXT);
                CREATE TABLE release_contracts(name TEXT PRIMARY KEY,body TEXT);
                CREATE TABLE release_daily_summary(instrument_id INTEGER,series_id INTEGER,source TEXT,rows INTEGER,first TEXT,last TEXT);
                """
            )
            db.executemany(
                "INSERT INTO release_instruments VALUES(?,?,?,'cmes',?,'equity')",
                [(iid, sec, f"Stock{iid}", "XSHG" if sec.endswith(".XSHG") else "XSHE") for iid, sec in securities],
            )
            db.executemany(
                "INSERT INTO release_identifiers VALUES(?,?,?,'venue_equity_code',NULL,NULL,'unknown','cmes-v1')",
                [(f"id:{iid}", sec, iid) for iid, sec in securities],
            )
            db.execute("INSERT INTO source_assets VALUES('cmes:base','{\"sha256\":\"base\"}')")
            db.execute("INSERT INTO data_batches VALUES(1,'cmes-import-1',1,'b','m','{}','p')")
            db.execute("INSERT INTO batch_inputs VALUES(1,'cmes:base')")
            for d in ("2026-10-19", "2026-10-20", "2026-10-21"):
                db.execute("INSERT INTO calendar VALUES(?,'cmes',1)", (d,))
            db.execute(
                "INSERT INTO series_contracts VALUES(1,?)",
                (canonical({"source": "cmes", "table": "bars_1d", "price_basis": "raw"}).decode(),),
            )
            db.execute(
                "INSERT INTO release_contracts VALUES('minute_selection',?)",
                (canonical({"sources": {"cmes": 7}, "canonical_series": [7]}).decode(),),
            )
            fin_set_sha = table_set_hash([])
            fin_contract = {
                "schema": fin_tables.VERSION,
                "table_names": sorted(fin_tables.TABLES),
                "candidate_ids": ["fin-c1"],
                "table_set_sha256": fin_set_sha,
            }
            db.execute(
                "INSERT INTO release_contracts VALUES('financial_reference_tables',?)",
                (canonical(fin_contract).decode(),),
            )
            db.executemany(
                "INSERT INTO release_daily_summary VALUES(?,1,'cmes',?,'2026-10-19','2026-10-21')",
                [(iid, 2 if iid in missing_iids else 3) for iid, _ in securities],
            )
            db.commit()

        with closing(connection(writer.work / "spill", memory="256MB", threads=2)) as c:
            missing_sql = ",".join(map(str, sorted(missing_iids)))
            daily_sql = f"""
                SELECT 1::INTEGER AS series_id, iid::INTEGER AS instrument_id, d::DATE AS trade_date,
                10.0::DECIMAL(38,12) AS open_price, 10.5::DECIMAL(38,12) AS high_price,
                9.8::DECIMAL(38,12) AS low_price, 10.2::DECIMAL(38,12) AS close_price,
                1000::BIGINT AS volume_shares, 10200.0::DECIMAL(38,12) AS turnover_cny,
                '10.0'::VARCHAR AS preclose, 1::INTEGER AS batch_id, 'cmes'::VARCHAR AS "source",
                'cmes:base'::VARCHAR AS source_asset_id, 'd.csv'::VARCHAR AS source_member,
                iid::BIGINT AS source_row, NULL::VARCHAR AS response_id, '2026-10-21T08:00:00+00:00'::VARCHAR AS observed_at,
                NULL::VARCHAR AS historical_available_at, NULL::VARCHAR AS tradestatus, NULL::VARCHAR AS is_st,
                md5(iid::VARCHAR || d)::VARCHAR AS row_hash, md5(iid::VARCHAR || d)::VARCHAR AS source_locator_hash,
                CASE WHEN iid <= 2600 THEN 'SH.' || lpad((600000 + iid)::VARCHAR, 6, '0')
                     ELSE 'SZ.' || lpad((iid - 2600)::VARCHAR, 6, '0') END AS source_symbol
                FROM range(1, {n_stocks + 1}) r(iid)
                CROSS JOIN (VALUES ('2026-10-19'), ('2026-10-20'), ('2026-10-21')) t(d)
                WHERE NOT (d = '2026-10-20' AND iid IN ({missing_sql}))
                ORDER BY instrument_id, trade_date
            """
            d_obj = writer.parquet(c, daily_sql, [], "cmes-5200-1d", table="market.bars_1d")

        files = [
            dict(
                d_obj,
                table="bars_1d",
                series_id=1,
                instrument_id=iid,
                rows=2 if iid in missing_iids else 3,
                first_date="2026-10-19",
                last_date="2026-10-21",
                scope_start="2026-10-19",
                scope_end="2026-10-21",
                duplicate_keys=0,
            )
            for iid, _ in securities
        ]
        total_rows = n_stocks * 3 - len(missing_iids)
        writer.publish(
            {
                "metadata": writer.object(meta_path, "sqlite3"),
                "files": files,
                "input_dispositions": {"cmes:base": {"input_rows": total_rows, "adopted": total_rows}},
                "cmes": {"source": "cmes", "mapping_version": "cmes-v1", "mapping_sha256": "m"},
                "financial_reference_tables": fin_contract,
                "financial_table_validation": {"table_set_sha256": fin_set_sha},
            },
            expected_parent=None,
        )

    cmes_raw = tmp_path / "cmes-raw"
    split_dir = cmes_raw / "packages" / "split_daily"
    split_dir.mkdir(parents=True)
    sec_by_iid = dict(securities)
    for iid in sorted(missing_iids):
        sec = sec_by_iid[iid]
        code = ("SH." if sec.endswith(".XSHG") else "SZ.") + sec[:6]
        with (split_dir / f"{code}.csv").open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(
                [
                    ["股票代码", "时间", "开盘价", "最高价", "最低价", "收盘价", "昨收价", "成交量", "成交额"],
                    [code, "2026-10-20", "10.0", "10.6", "9.9", "10.4", "10.2", "5.0", "5.2"],
                ]
            )

    inc_root = tmp_path / "updater-5200"
    initialize(
        inc_root,
        dict(
            sdk_path="unused",
            seed_directory=None,
            cmes_raw_root=str(cmes_raw),
            base_release={"root": str(market_root), "mode": "current"},
            minute_window=DEFAULT_MINUTE_WINDOW,
            interval=0,
            timeout=30,
            budget_bytes=10**9,
            free_reserve_bytes=0,
            ready_time="20:30",
            timezone="Asia/Shanghai",
            daily_sources=["baostock", "sohu"],
            retry_window_days=15,
        ),
    )
    store = IncrementStore(inc_root)
    plan = due_plan(
        store,
        datetime(2026, 10, 21, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        fetch_calendar=False,
    )
    # 2026-10-19 & 2026-10-21 have all 5,200 stocks; ONLY 2026-10-20 (missing 5 of 5,200) is selected!
    assert plan["days"] == ["2026-10-20"]

    members = [{"security": sec, "name": f"Stock{iid}", "source": "test"} for iid, sec in securities]
    store.plan("2026-10-20", members)
    covered_cnt = mark_baseline_covered(store, "2026-10-20")
    assert covered_cnt == n_stocks - len(missing_iids)
    pending_daily = {r["security"] for r in store.pending("2026-10-20", "daily")}
    assert pending_daily == {sec_by_iid[iid] for iid in missing_iids}

    sup = supplement_cmes_raw(store, ["2026-10-20"])
    assert sup["adopted_daily_rows"] == 5
    assert store.pending("2026-10-20", "daily") == []
    store.close()


def test_partial_1_bar_published_then_cmes_completed_to_240_bars_end_to_end(tmp_path):
    """Verify completing an ALREADY-published 1-bar partial minute day to 240 bars via CMES raw:
    1) Publish 1 bar on 2026-10-21 (CMES series 7) AND 1 bar on 2026-10-26 (Sina series 6).
    2) Update CMES raw packages to full 240 regular-session bars on BOTH days.
    3) Verify due_plan selects BOTH days, direct supplement_cmes_raw adopts the missing bars and
       upgrades state to 'complete', publish_increment publishes R3, and MarketRelease + minute_prices
       read back all 240 bars on both days (and also verify a fresh IncrementStore with empty scopes).
    """
    market_root = tmp_path / "cmes-market"
    _create_categorized_cmes_baseline(market_root, include_early_1m=False)

    cmes_raw = tmp_path / "cmes-raw"
    a1m_dir = cmes_raw / "packages" / "a_stock_1min" / "by-year" / "2026"
    a1m_dir.mkdir(parents=True)
    csv_1m = a1m_dir / "SH.600000.csv"
    header = ["股票代码", "时间", "开盘价", "最高价", "最低价", "收盘价", "成交量", "成交额"]

    # Step 1: Write ONLY 1 minute bar for 2026-10-21 in CMES raw, and 1 Sina bar for 2026-10-26, then publish R2!
    with csv_1m.open("w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows(
            [
                header,
                ["SH.600000", "2026-10-21 09:31:00", "10.1", "10.3", "10.0", "10.2", "100", "1020"],
            ]
        )

    inc_root = tmp_path / "updater"
    initialize(
        inc_root,
        dict(
            sdk_path="unused",
            seed_directory=None,
            cmes_raw_root=str(cmes_raw),
            base_release={"root": str(market_root), "mode": "current"},
            minute_window=DEFAULT_MINUTE_WINDOW,
            interval=0,
            timeout=30,
            budget_bytes=10**9,
            free_reserve_bytes=0,
            ready_time="20:30",
            timezone="Asia/Shanghai",
            daily_sources=["baostock", "sohu"],
            retry_window_days=30,
        ),
    )
    store = IncrementStore(inc_root)
    store.seed([])
    member = [{"security": "600000.XSHG", "name": "浦发银行", "source": "sina_current_membership"}]
    with store.db:
        for d in ("2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"):
            store.db.execute("INSERT OR REPLACE INTO calendar VALUES(?,1,'test')", (d,))
    for d in ("2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"):
        store.plan(d, member)
        mark_baseline_covered(store, d)

    sup1 = supplement_cmes_raw(store, ["2026-10-21"])
    assert sup1["adopted_minute_rows"] == 1

    with store.db:
        store.capture({"sha256": "s-asset", "path": "test", "source": "test"})
        vals = normalize_values({"open": "10.5", "high": "10.8", "low": "10.4", "close": "10.6", "volume": "500", "amount": "5300"})
        for d in ("2026-10-22", "2026-10-23", "2026-10-26"):
            store.observe("baostock", "1d", "600000.XSHG", d, vals, "s-asset", 0, d + "T12:00:00Z")
            store.cover(d, "600000.XSHG", "daily", {"state": "complete", "observed_count": 1, "source": "baostock", "source_asset_id": "s-asset"})
            store.finish(d, "600000.XSHG", "daily")
        for d in ("2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"):
            store.cover(d, "600000.XSHG", "factor", {"state": "no_factor_event", "observed_count": 0, "source": "baostock", "source_asset_id": "s-asset"})
            store.finish(d, "600000.XSHG", "factor")
        # 2026-10-20 left window_expired for now; 2026-10-26 gets 1 partial Sina bar (series 6).
        store.cover("2026-10-20", "600000.XSHG", "minute", {"state": "window_expired", "observed_count": 0, "source_asset_id": "s-asset"})
        store.finish("2026-10-20", "600000.XSHG", "minute")
        m_sina = dict(vals, label_at="2026-10-26 09:31:00+08:00")
        store.observe("sina", "1m", "600000.XSHG", "2026-10-26", m_sina, "s-asset", 0, "2026-10-26T08:00:00Z")
        store.cover("2026-10-26", "600000.XSHG", "minute", {"state": "partial", "observed_count": 1, "source": "sina", "source_asset_id": "s-asset"})
        store.finish("2026-10-26", "600000.XSHG", "minute")
    store.close()

    r2 = publish_increment(inc_root)
    assert r2["release_id"] == 2
    rel2 = MarketRelease(market_root)
    assert len(rel2.read("bars_1m", "600000.XSHG", "2026-10-21T00:00:00+08:00", "2026-10-21T23:59:59+08:00")) == 1
    assert len(rel2.read("bars_1m", "600000.XSHG", "2026-10-26T00:00:00+08:00", "2026-10-26T23:59:59+08:00")) == 1

    # Step 2: Update CMES raw package in-place to full 240 regular-session bars for 2026-10-21 AND 2026-10-26!
    full_rows = [header]
    for d, hi_px, close_px in (("2026-10-21", "10.3", "10.2"), ("2026-10-26", "10.8", "10.7")):
        for lbl in sorted(session_labels(d)):
            full_rows.append(["SH.600000", lbl, "10.1", hi_px, "10.0", close_px, "100", "1020"])
    with csv_1m.open("w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows(full_rows)

    # Also verify a FRESH IncrementStore (empty scopes) sees 2026-10-21 & 2026-10-26 as partial gaps in R2!
    fresh_root = tmp_path / "fresh-updater"
    initialize(fresh_root, json.loads((inc_root / "CONFIG.json").read_bytes()))
    fresh_store = IncrementStore(fresh_root)
    with fresh_store.db:
        for d in ("2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-26"):
            fresh_store.db.execute("INSERT OR REPLACE INTO calendar VALUES(?,1,'test')", (d,))
    fresh_plan = due_plan(
        fresh_store,
        datetime(2026, 10, 26, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        fetch_calendar=False,
    )
    assert "2026-10-21" in fresh_plan["days"] and "2026-10-26" in fresh_plan["days"]
    # Direct supplement_cmes_raw on fresh_store (even before store.plan!) adopts 240+240=480 rows!
    fresh_sup = supplement_cmes_raw(fresh_store, ["2026-10-21", "2026-10-26"])
    assert fresh_sup["adopted_minute_rows"] == 480
    fresh_store.close()

    # Step 3: On the ORIGINAL IncrementStore (scopes already existed & published 1 bar in R2):
    # due_plan MUST select 2026-10-21 and 2026-10-26, and direct rescan MUST add 239 + 240 = 479 new CMES rows!
    store = IncrementStore(inc_root)
    plan_after_update = due_plan(
        store,
        datetime(2026, 10, 26, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        fetch_calendar=False,
    )
    assert "2026-10-21" in plan_after_update["days"]
    assert "2026-10-26" in plan_after_update["days"]

    sup2 = supplement_cmes_raw(store, ["2026-10-21", "2026-10-26"])
    assert sup2["adopted_minute_rows"] == 239 + 240
    for d in ("2026-10-21", "2026-10-26"):
        st, cnt = store.db.execute(
            "SELECT state, observed_count FROM coverage WHERE day=? AND security='600000.XSHG' AND kind='minute'",
            (d,),
        ).fetchone()
        assert (st, cnt) == ("complete", 240)
    store.close()

    # Step 4: Publish R3 and verify formal MarketRelease + minute_prices read back all 240 bars!
    r3 = publish_increment(inc_root)
    assert r3["release_id"] == 3
    assert r3["adopted_days_by_table"]["bars_1m"] == ["2026-10-21", "2026-10-26"]

    rel3 = MarketRelease(market_root)
    assert len(rel3.read("bars_1m", "600000.XSHG", "2026-10-21T00:00:00+08:00", "2026-10-21T23:59:59+08:00")) == 240
    assert len(rel3.read("bars_1m", "600000.XSHG", "2026-10-26T00:00:00+08:00", "2026-10-26T23:59:59+08:00")) == 240

    binding3 = {"market_release": {"root": str(market_root), "release_id": 3, "manifest_sha256": rel3.sha256}}
    mp_21 = minute_prices(binding3, "600000.XSHG", "2026-10-21T09:30:00+08:00", "2026-10-21T15:00:00+08:00")
    mp_26 = minute_prices(binding3, "600000.XSHG", "2026-10-26T09:30:00+08:00", "2026-10-26T15:00:00+08:00")
    assert len(mp_21["rows"]) == 240 and all(r["series_id"] == 7 for r in mp_21["rows"])
    assert len(mp_26["rows"]) == 240 and all(r["series_id"] == 7 and Decimal(r["close"]) == Decimal("10.7") for r in mp_26["rows"])
    # Historical R2 remains immutable (1 Sina bar on 2026-10-26)!
    assert len(MarketRelease(market_root, 2).read("bars_1m", "600000.XSHG", "2026-10-26T00:00:00+08:00", "2026-10-26T23:59:59+08:00", series_id=6)) == 1



def test_setup_generates_report_configuration_by_default(tmp_path):
    script = Path(__file__).parents[2] / "scripts" / "setup_scheduled_collection.py"
    spec = importlib.util.spec_from_file_location("setup_collector_defaults", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    options = dict(updater_root=tmp_path / "inc", sdk_path=sdk, release_root=tmp_path / "release",
                   market_python=sys.executable, output_plist_dir=tmp_path / "plists")
    result = mod.setup_collection(**options)
    config = Path(result["collection_monitor_config"])
    assert json.loads(config.read_bytes())["release_root"] == str(tmp_path / "release")
    assert "collection_monitor" in result["plists"]
    from plistlib import loads
    facts = loads(Path(result["plists"]["scheduled_facts"]).read_bytes())
    assert "--due" in facts["ProgramArguments"] and facts["StartInterval"] == 900
    config.write_text('{"custom": true}')
    mod.setup_collection(**options)
    assert json.loads(config.read_bytes()) == {"custom": True}


def test_setup_keeps_monitor_and_launch_logs_off_the_market_disk(tmp_path):
    setup_path = Path(__file__).parents[2] / "scripts" / "setup_scheduled_collection.py"
    spec = importlib.util.spec_from_file_location("setup_collector_system_disk", setup_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from plistlib import loads

    sdk, state = tmp_path / "sdk", tmp_path / "internal"
    sdk.mkdir()
    res = mod.setup_collection(
        updater_root=tmp_path / "external" / "updater", sdk_path=sdk,
        release_root=tmp_path / "external" / "release", market_python=sys.executable,
        output_plist_dir=tmp_path / "plists", collection_state_dir=state,
    )
    assert res["collection_monitor_config"] == str(state / "monitor.json")
    assert res["collection_status_path"] == str(state / "collection-status.json")
    settings = json.loads((state / "monitor.json").read_bytes())
    assert settings["jobs"]["market"]["report"] == str(state / "market-evening-latest.json")
    for path in res["plists"].values():
        data = loads(Path(path).read_bytes())
        assert Path(data["StandardOutPath"]).parent == state / "logs"
        assert Path(data["StandardErrorPath"]).parent == state / "logs"
    close = loads(Path(res["plists"]["market_close_capture"]).read_bytes())
    assert close["ProgramArguments"][1] == str(state / "run-close-capture.sh")
    evenings = loads(Path(res["plists"]["market_evening_publish"]).read_bytes())
    assert str(state / "market-evening-latest.json") in evenings["ProgramArguments"]
