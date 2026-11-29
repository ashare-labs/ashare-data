"""Read and materialize the legacy Mini daily metadata overlay."""

from contextlib import closing
import sqlite3

from ashare_data.core.model import require

CONTRACT = "daily_metadata_delta"
SCHEMA = "ad.daily-metadata-delta.v1"
ADDITIVE_TABLES = {
    "source_assets": ("asset_id",),
    "source_aliases": ("alias_id",),
    "data_batches": ("batch_id",),
    "batch_inputs": ("batch_id", "asset_id"),
}
SUMMARY = "release_daily_summary"
TABLES = {**ADDITIVE_TABLES, SUMMARY: ("instrument_id", "series_id", "source")}


def overlay_path(release, *, verify_digest=False):
    desc = release.manifest.get(CONTRACT)
    if not desc:
        return None
    require(isinstance(desc, dict) and desc.get("schema") == SCHEMA and isinstance(desc.get("object"), dict),
            "DAILY_METADATA_SCHEMA", "Unsupported legacy daily metadata")
    obj = desc["object"]
    path = release.verify(obj)
    require(path.stat().st_size == obj["bytes"], "DAILY_METADATA_INTEGRITY", "Daily metadata size changed")
    if verify_digest:
        from ashare_data.storage.market_release import sha_file

        require(sha_file(path) == obj["sha256"], "DAILY_METADATA_INTEGRITY", "Daily metadata bytes changed")
    return path


def _match(db, table):
    def columns(schema):
        return [r[1] for r in db.execute(f"PRAGMA {schema}.table_info({table})")]

    cols = columns("main")
    require(cols and cols == columns("daily_delta"), "DAILY_METADATA_SCHEMA",
            f"Daily metadata layout disagrees with inherited {table}")
    keys = TABLES[table]
    if table == "source_aliases" and "alias_id" not in cols:
        keys = ("instrument_id", "source_symbol", "source_identifier", "source_version")
    keys = [k for k in keys if k in cols]
    require(bool(keys), "DAILY_METADATA_SCHEMA", f"Daily metadata key is absent: {table}")
    return cols, " AND ".join(f"b.{k}=d.{k}" for k in keys)


def _attach(db, path):
    db.execute("ATTACH DATABASE ? AS daily_delta", (path.as_uri() + "?mode=ro&immutable=1",))


def install(db, path):
    """Install a release-specific read view without changing the immutable base file."""
    _attach(db, path)
    for table in TABLES:
        _, match = _match(db, table)
        where = f" WHERE NOT EXISTS (SELECT 1 FROM daily_delta.{table} d WHERE {match})" if table == SUMMARY else ""
        db.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM daily_delta.{table} "
                   f"UNION ALL SELECT b.* FROM main.{table} b{where}")


def fold(db, path):
    """Replay append-only evidence and replace only matching summary keys in a writable copy."""
    _attach(db, path)
    with db:
        for table in ADDITIVE_TABLES:
            _, match = _match(db, table)
            collision = db.execute(f"SELECT 1 FROM daily_delta.{table} d JOIN main.{table} b ON "
                                   + match + " LIMIT 1").fetchone()
            require(collision is None, "DAILY_METADATA_OVERLAP", f"Overlay changes inherited {table}")
            db.execute(f"INSERT INTO main.{table} SELECT * FROM daily_delta.{table}")
        _, match = _match(db, SUMMARY)
        db.execute(f"DELETE FROM main.{SUMMARY} AS b WHERE EXISTS (SELECT 1 FROM daily_delta.{SUMMARY} d WHERE {match})")
        db.execute(f"INSERT INTO main.{SUMMARY} SELECT * FROM daily_delta.{SUMMARY}")
    db.execute("DETACH DATABASE daily_delta")


def validate_fold(previous, metadata_path):
    """An unrelated publication must inherit the same overlay or retain every additive row."""
    delta = overlay_path(previous, verify_digest=True)
    with closing(sqlite3.connect(metadata_path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        _attach(db, delta)
        for table in ADDITIVE_TABLES:
            cols, match = _match(db, table)
            equality = " AND ".join(f'b."{col}" IS d."{col}"' for col in cols)
            missing = db.execute(f"SELECT 1 FROM daily_delta.{table} d WHERE NOT EXISTS "
                                 f"(SELECT 1 FROM main.{table} b WHERE {match} AND {equality}) LIMIT 1").fetchone()
            require(missing is None, "DAILY_METADATA_HISTORY", f"Publication lost overlay {table}")
