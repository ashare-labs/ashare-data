import sqlite3

from ashare_data.product.market_release import _captured_response_assets


def test_frozen_response_assets_include_base_delta_and_cross_layer_aliases():
    with sqlite3.connect(":memory:") as db:
        db.execute("ATTACH DATABASE ':memory:' AS daily_delta")
        for schema in ("main", "daily_delta"):
            db.execute(f"CREATE TABLE {schema}.source_assets(asset_id TEXT PRIMARY KEY, body TEXT)")
            db.execute(f"CREATE TABLE {schema}.source_aliases(source_version TEXT, instrument_id INTEGER)")
        db.execute("CREATE INDEX main.by_version ON source_aliases(source_version)")
        db.executemany("INSERT INTO main.source_assets VALUES (?,?)", [
            ("response:base", "base"), ("response:forward", "forward"),
            ("response;other", "ordinary"), ("response:wrong", "wrong security"),
        ])
        db.executemany("INSERT INTO daily_delta.source_assets VALUES (?,?)", [
            ("response:delta", "delta"), ("response:backward", "backward"),
        ])
        db.executemany("INSERT INTO main.source_aliases VALUES (?,?)", [
            ("response:base", 1), ("response:backward", 1),
            ("response;other", 1), ("response:wrong", 2),
        ])
        db.executemany("INSERT INTO daily_delta.source_aliases VALUES (?,?)", [
            ("response:base", 1), ("response:delta", 1), ("response:forward", 1),
        ])
        for table in ("source_assets", "source_aliases"):
            db.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM daily_delta.{table} "
                       f"UNION ALL SELECT * FROM main.{table}")
        assert sorted(_captured_response_assets(db, [1])) == ["backward", "base", "delta", "forward"]
        assert list(_captured_response_assets(db, [2])) == ["wrong security"]


def test_frozen_response_assets_without_delta():
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE source_assets(asset_id TEXT PRIMARY KEY, body TEXT)")
        db.execute("CREATE TABLE source_aliases(source_version TEXT, instrument_id INTEGER)")
        db.execute("INSERT INTO source_assets VALUES ('response:base', 'base')")
        db.execute("INSERT INTO source_aliases VALUES ('response:base', 1)")
        assert list(_captured_response_assets(db, [1])) == ["base"]
