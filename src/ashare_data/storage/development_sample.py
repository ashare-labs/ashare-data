"""A relocatable development MarketRelease projected from one frozen formal version."""

from collections import defaultdict
from contextlib import closing
from pathlib import Path
import json
import re
import sqlite3
from tempfile import NamedTemporaryFile, TemporaryDirectory

from ashare_data.core.model import require
from ashare_data.providers.cmes import native_security, normalize_security
from ashare_data.storage.market_release import MarketRelease, ReleaseWriter, atomic_write, canonical, connection

from ashare_data.storage.offline_market import _day
from ashare_data.storage.sample_references import financial_sample, metadata_source

SAMPLE_TYPES = ("bars_1d", "bars_1m", "calendar", "security_status", "scheduled_facts", "membership")
_MEMBERSHIP_GROUP = re.compile(r"(?:csi_index/[0-9]{6}|sw_industry/[0-9]{6}\.SI)")


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _table_copy(source, target, table, where="", args=(), *, schema_only=False):
    item = source.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if item is None:
        return
    target.execute(item[0])
    if schema_only:
        return
    name = _quoted(table)
    rows = source.execute(f"SELECT * FROM {name}" + (" WHERE " + where if where else ""), args)
    placeholders = ",".join("?" for _ in rows.description)
    while batch := rows.fetchmany(2048):
        target.executemany(f"INSERT INTO {name} VALUES ({placeholders})", batch)


def _in(column, items):
    return f"{column} IN (" + ",".join("?" for _ in items) + ")" if items else "0"


def _native_id(security):
    if re.fullmatch(r"[0-9]{6}\.(?:XBEI|XBSE|BJ)", security):
        return "bj" + security[:6]
    return native_security(security).replace(".", "").lower()


def _metadata(release, target, ids, securities, types, start, end, summary, batches, assets, financial, batch_keys):
    with metadata_source(release) as source, closing(sqlite3.connect(target)) as db:
        _table_copy(source, db, "metadata", schema_only=True)
        db.execute("CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO metadata VALUES('calendar_scope',?)", (
            canonical({"scope": "development sample only", "start": start, "end": end,
                       "calendar_included": "calendar" in types}).decode(),
        ))
        for table in ("release_instruments", "release_identifiers", "source_aliases",
                      "release_issuer_instruments"):
            _table_copy(source, db, table, _in("instrument_id", ids), ids)
        issuer_ids = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='release_issuer_instruments'").fetchone():
            issuer_ids = [r[0] for r in db.execute("SELECT DISTINCT issuer_id FROM release_issuer_instruments")]
        _table_copy(source, db, "release_issuers", _in("issuer_id", issuer_ids), issuer_ids)
        _table_copy(source, db, "series_contracts")
        _table_copy(source, db, "release_contracts", "name='minute_selection'")
        if financial:
            db.execute("CREATE TABLE IF NOT EXISTS release_contracts(name TEXT PRIMARY KEY,body TEXT)")
            db.execute("INSERT INTO release_contracts VALUES('financial_reference_tables',?)",
                       [json.dumps(financial)])
        keys = [canonical({"security": sec}).decode() for sec in securities]
        for name in ("cmes_business_selection", "cmes_business_conflicts"):
            _table_copy(source, db, name, "table_name='reference.cmes_company' AND " +
                        _in("business_key", keys), keys)
        # Capture batches can be distinct from price batches, including non-CMES corporate evidence.
        if batch_keys:
            batches = sorted(set(batches) | {r[0] for r in source.execute(
                "SELECT batch_id FROM data_batches WHERE " + _in("batch_key", batch_keys), sorted(batch_keys))})
        ios = sorted({_native_id(s) for s in securities})
        _table_copy(source, db, "listing_facts", _in("symbol", ios), ios,
                    schema_only="security_status" not in types)
        _table_copy(source, db, "code_events",
                    f"({_in('old_symbol', ios)} OR {_in('new_symbol', ios)})", ios + ios,
                    schema_only="security_status" not in types)
        _table_copy(source, db, "calendar", "date BETWEEN ? AND ?", [start, end],
                    schema_only="calendar" not in types)
        _table_copy(source, db, "cmes_calendar", "trade_date BETWEEN ? AND ?", [start, end],
                    schema_only="calendar" not in types)
        _table_copy(source, db, "cmes_st", _in("security", securities) + " AND trade_date BETWEEN ? AND ?",
                    [*securities, start, end], schema_only="security_status" not in types)
        if "security_status" in types and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='cmes_st'").fetchone():
            # Negative ST membership is observable only on a real source snapshot date.
            source_days = "sample_st_snapshot_dates" if source.execute(
                "SELECT 1 FROM sqlite_master WHERE name='sample_st_snapshot_dates'").fetchone() else "cmes_st"
            db.execute("CREATE TABLE sample_st_snapshot_dates(trade_date TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO sample_st_snapshot_dates VALUES(?)", source.execute(
                f"SELECT DISTINCT trade_date FROM {source_days} WHERE trade_date BETWEEN ? AND ?", (start, end)))
        _table_copy(source, db, "increment_coverage", _in("security", securities) + " AND day BETWEEN ? AND ?",
                    [*securities, start, end], schema_only="security_status" not in types)
        _table_copy(source, db, "increment_instruments", _in("security", securities), securities,
                    schema_only="security_status" not in types)
        _table_copy(source, db, "data_batches", _in("batch_id", batches), batches)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='data_batches'").fetchone():
            source_batches = db.execute("SELECT batch_id,release_id FROM data_batches").fetchall()
            db.execute("CREATE TABLE sample_source_batch_releases(batch_id INTEGER PRIMARY KEY,"
                       " source_release_id INTEGER NOT NULL)")
            db.executemany("INSERT INTO sample_source_batch_releases VALUES(?,?)", source_batches)
            db.execute("UPDATE data_batches SET release_id=1")
        # Copy only retained response references, not whole batch inventories.
        for table in ("cmes_calendar", "cmes_st"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                assets.update(r[0] for r in db.execute(f"SELECT DISTINCT source_asset_id FROM {table}")
                              if r[0] is not None)
        # SQLite bindings vary by installation. Each subset is bounded before transport.
        asset_ids = sorted(assets)
        _table_copy(source, db, "source_assets", schema_only=True)
        _table_copy(source, db, "batch_inputs", schema_only=True)
        for offset in range(0, len(asset_ids), 500):
            chunk = asset_ids[offset:offset + 500]
            for tbl in ("source_assets", "batch_inputs"):
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (tbl,)).fetchone():
                    continue
                condition = _in("asset_id", chunk)
                args = list(chunk)
                if tbl == "batch_inputs":
                    condition += " AND " + _in("batch_id", batches)
                    args += batches
                rows = source.execute(f"SELECT * FROM {tbl} WHERE " + condition, args)
                db.executemany(f"INSERT INTO {tbl} VALUES (" + ",".join("?" for _ in rows.description)
                               + ")", (tuple(r) for r in rows))
        _table_copy(source, db, "release_daily_summary", schema_only=True)
        db.execute("CREATE TABLE IF NOT EXISTS release_daily_summary(instrument_id INTEGER,series_id INTEGER,"
                   "source TEXT,rows INTEGER,first TEXT,last TEXT)")
        has_series = any(r[1] == "series_id"
                         for r in db.execute("PRAGMA table_info(release_daily_summary)"))
        combined = {}
        for (iid, series, src), (total, lo, hi) in summary.items():
            k = (iid, series, src) if has_series else (iid, src)
            old = combined.get(k)
            combined[k] = (old[0] + total, min(old[1], lo), max(old[2], hi)) if old else (total, lo, hi)
        names = "instrument_id," + ("series_id," if has_series else "") + "source,rows,first,last"
        placeholders = "?,?,?,?,?,?" if has_series else "?,?,?,?,?"
        db.executemany(f"INSERT INTO release_daily_summary({names}) VALUES ({placeholders})",
                       [(*k, n, lo, hi) for k, (n, lo, hi) in combined.items()])
        db.commit()


def _membership_sample(source, writer, start, end, groups):
    from ashare_data.storage.membership_release import CONTRACT, object_bytes

    def copy(item, kind):
        data = object_bytes(source.root, item)
        with NamedTemporaryFile(dir=writer.work, delete=False) as tmp:
            tmp.write(data)
            path = Path(tmp.name)
        try:
            return writer.object(path, kind, table="reference.membership")
        finally:
            path.unlink(missing_ok=True)

    selected = []
    for descriptor in source.manifest.get(CONTRACT, []):
        if descriptor["kind"] + "/" + descriptor["group"] not in groups:
            continue
        if descriptor["historical"]:
            if descriptor["effective_through"] < start or descriptor["effective_from"] > end:
                continue
        elif not start <= descriptor["observed_day"] <= end:
            continue
        entry = {**descriptor, **copy(descriptor, "json")}
        if "artifact" in descriptor:
            entry["artifact"] = copy(descriptor["artifact"], "archive")
        selected.append(entry)
    return CONTRACT, selected


def _scheduled_sample(source, writer, sample, start, end, securities, facts_kinds):
    from ashare_data.storage.scheduled_facts import _COLUMNS, build_manifest, layers

    paths = [str(source.verify(v["object"])) for v in layers(source.manifest)
             if set(v["kinds"]).intersection(facts_kinds)]
    if not paths:
        return None, {}
    # A lifetime observation outside the window can still determine whether a stock
    # was listed inside it; its original observed_at still controls availability.
    query = (
        "SELECT DISTINCT " + ",".join(_COLUMNS) + " FROM read_parquet(?, union_by_name=true) "
        "WHERE security=ANY(?) AND kind=ANY(?) AND "
        "(kind='security_lifetime' OR effective_date BETWEEN ? AND ? OR "
        "(kind='filing' AND effective_date<=? AND CAST(observed_at AS TIMESTAMPTZ) < "
        "CAST(? AS TIMESTAMPTZ) + INTERVAL '1 day')) ORDER BY record_sha256"
    )
    with closing(connection(threads=2)) as db:
        cursor = db.execute(query, [paths, securities, facts_kinds, start, end, end, end + "T00:00:00+08:00"])
        names = [column[0] for column in cursor.description]
        observations = [dict(zip(names, values, strict=True)) for values in cursor.fetchall()]
    counts = defaultdict(int)
    for observation in observations:
        counts[observation["kind"]] += 1
    return build_manifest(writer, sample, observations), dict(counts)


def export_sample(release_root, destination, *, securities, start, end, types=("bars_1d", "calendar"),
                  release_id=None, manifest_sha256=None, membership_groups=(), facts_kinds=None, warmup_sessions=20):
    start, end = _day(start), _day(end)
    require(start <= end, "SAMPLE_DATES", "Start must not follow end")
    release = MarketRelease(release_root, release_id, expected_manifest_sha256=manifest_sha256)
    securities = sorted({s if s in release.identifiers else normalize_security(s) for s in securities})
    require(securities and set(securities) <= release.identifiers.keys(), "SAMPLE_SECURITY",
            "Select explicit security codes present in the pinned release",
            {"unknown": sorted(set(securities) - release.identifiers.keys())})
    types = sorted(set(types))
    require(types and set(types) <= set(SAMPLE_TYPES), "SAMPLE_TYPE", "Unknown sample data type")
    membership_groups = sorted(set(membership_groups))
    require(
        ("membership" in types) == bool(membership_groups)
        and all(_MEMBERSHIP_GROUP.fullmatch(group) for group in membership_groups),
        "SAMPLE_MEMBERSHIP", "Select membership groups as csi_index/000300 or sw_industry/801010.SI",
    )
    price_sample = any(t.startswith("bars_") for t in types)
    effective_types = set(types)
    if price_sample:
        effective_types.update(("bars_1d", "calendar", "security_status"))
        if release.manifest.get("scheduled_facts"):
            effective_types.add("scheduled_facts")
    effective_types = sorted(effective_types)
    if "scheduled_facts" in effective_types:
        from ashare_data.storage.scheduled_facts import KINDS

        facts_kinds = sorted(set(facts_kinds) if facts_kinds is not None else KINDS)
        require(facts_kinds and set(facts_kinds) <= KINDS, "SAMPLE_FACTS", "Select supported fact kinds")
    else:
        require(facts_kinds is None, "SAMPLE_FACTS", "Fact kinds require the scheduled_facts sample type")
    out = Path(destination).expanduser().resolve()
    require(not out.is_relative_to(release.root) and not out.exists(), "SAMPLE_DESTINATION",
            "Choose a new directory outside the source release")
    require(out.parent.is_dir(), "SAMPLE_DESTINATION", "Destination parent directory does not exist")
    ids = sorted({release.identifiers[s] for s in securities})
    by_table = defaultdict(int)
    missing = []
    require(type(warmup_sessions) is int and warmup_sessions >= 0, "SAMPLE_WARMUP", "Use a nonnegative warmup")
    with release.metadata() as db:
        before = [r[0] for r in db.execute(
            "SELECT date FROM calendar WHERE date < ? ORDER BY date DESC LIMIT ?", (start, max(1, warmup_sessions)))]
        successor = db.execute("SELECT min(date) FROM calendar WHERE date>?", (end,)).fetchone()[0]
        issuer_ids = [r[0] for r in db.execute("SELECT DISTINCT issuer_id FROM release_issuer_instruments "
                     "WHERE " + _in("instrument_id", ids), ids)] if db.execute(
                         "SELECT 1 FROM sqlite_master WHERE name='release_issuer_instruments'").fetchone() else []
    data_start = before[-1] if before else start
    calendar_end = successor or end
    # Calendar and listing/status context are intrinsic dependencies of executable bar samples.
    receipt = dict(schema="ad-market-dev-sample.v1",
                   source_release_id=release.release_id, source_manifest_sha256=release.sha256,
                   securities=securities, first_date=start, last_date=end, types=types, included_types=effective_types,
                   context=dict(first_date=data_start, last_calendar_date=calendar_end,
                                previous_sessions=len(before), requested_warmup_sessions=warmup_sessions,
                                next_session=successor),
                   membership_groups=membership_groups, facts_kinds=facts_kinds or [],
                   usage="development projection only; not a production replacement")
    with TemporaryDirectory(prefix=".market-sample-", dir=out.parent) as workspace:
        stage = Path(workspace) / "sample"
        with ReleaseWriter(stage, free_reserve_bytes=0) as writer, closing(connection()) as c:
            objects, batches, assets, summary = [], set(), set(), {}
            for table in [t for t in effective_types if t.startswith("bars_")]:
                for iid in ids:
                    lo_date = data_start if table == "bars_1d" else start
                    items = release.selected_files(table, iid, lo_date, end)
                    found = False
                    for series in sorted({i["series_id"] for i in items}):
                        relation = release._scoped_relation(
                            [i for i in items if i["series_id"] == series], series)
                        query = f"SELECT * FROM {relation} WHERE trade_date BETWEEN ?::DATE AND ?::DATE"
                        params = [lo_date, end]
                        total, lo, hi = c.execute(
                            f"SELECT count(*),min(trade_date),max(trade_date) FROM ({query})", params
                        ).fetchone()
                        if total == 0:
                            continue
                        found = True
                        by_table[table] += total
                        if table == "bars_1d":
                            columns = {r[0] for r in c.execute(f"DESCRIBE {query}", params).fetchall()}
                            src_expr = '"source"' if "source" in columns else "'canonical'"
                            for source, n, lo_s, hi_s in c.execute(
                                f"SELECT {src_expr},count(*),min(trade_date),max(trade_date) "
                                f"FROM ({query}) GROUP BY 1", params
                            ).fetchall():
                                summary[(iid, series, source)] = (n, str(lo_s), str(hi_s))
                        columns = {r[0] for r in c.execute(f"DESCRIBE {query}", params).fetchall()}
                        batches.update(r[0] for r in c.execute(f"SELECT DISTINCT batch_id FROM ({query})",
                                                               params).fetchall() if r[0] is not None)
                        if "source_asset_id" in columns:
                            assets.update(r[0] for r in c.execute(
                                f"SELECT DISTINCT source_asset_id FROM ({query})", params
                            ).fetchall() if r[0] is not None)
                        obj = writer.parquet(c, query, params, f"sample-{table}-{iid}-{series}")
                        objects.append(dict(obj, table=table, series_id=series, instrument_id=iid,
                                            rows=total, first_date=str(lo), last_date=str(hi),
                                            scope_start=str(lo), scope_end=str(hi), duplicate_keys=0))
                    if not found:
                        missing.append(dict(table=table, instrument_id=iid,
                                            securities=[s for s in securities if release.identifiers[s] == iid]))
            meta = writer.work / "sample.sqlite3"
            evidence, financial, batch_keys, ref_assets = financial_sample(
                release, writer, securities, issuer_ids, data_start, calendar_end)
            _metadata(release, meta, ids, securities, effective_types, data_start, calendar_end,
                      summary, sorted(batches), assets | ref_assets, financial, batch_keys)
            with closing(sqlite3.connect(meta)) as db:
                for datum, names in (
                    ("calendar", ("calendar", "cmes_calendar")),
                    ("security_status", ("listing_facts", "cmes_st", "increment_coverage")),
                ):
                    if datum in types:
                        by_table[datum] = {
                            table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                            for table in names if db.execute(
                                "SELECT 1 FROM sqlite_master WHERE name=?", (table,)
                            ).fetchone()
                        }
            manifest = dict(metadata=writer.object(meta, "sqlite3"), files=objects,
                            input_dispositions={}, sample=receipt)
            if evidence:
                manifest["evidence"] = evidence
            if financial:
                manifest["financial_reference_tables"] = financial
                manifest["financial_table_validation"] = {"table_set_sha256": financial["table_set_sha256"]}
            if release.manifest.get("cmes"):
                # Retain a narrow source marker, not the parent’s entire input inventory.
                manifest["cmes"] = {
                    key: release.manifest["cmes"][key]
                    for key in ("source", "mapping_version", "mapping_sha256")
                    if key in release.manifest["cmes"]
                } or {"source": "cmes"}
            if release.manifest.get("cmes_tables_contract") and any(
                    e.get("kind") == "cmes_table" for e in evidence):
                manifest["cmes_tables_contract"] = release.manifest["cmes_tables_contract"]
            if release.manifest.get("free_daily_updates"):
                manifest["free_daily_updates"] = {
                    day: identity for day, identity in release.manifest["free_daily_updates"].items()
                    if data_start <= day <= end
                }
                manifest["free_daily_contract"] = release.manifest.get("free_daily_contract", {})
            if membership_groups:
                contract, snapshots = _membership_sample(release, writer, start, end, membership_groups)
                if snapshots:
                    manifest[contract] = snapshots
                by_table["membership"] = {
                    group: sum(x["kind"] + "/" + x["group"] == group for x in snapshots)
                    for group in membership_groups
                }
            pointer = writer.publish(manifest, expected_parent=None)
            if facts_kinds:
                staged = MarketRelease(stage, 1, expected_manifest_sha256=pointer["sha256"])
                published, counts = _scheduled_sample(release, writer, staged, data_start, end, securities, facts_kinds)
                by_table["scheduled_facts"] = {k: counts.get(k, 0) for k in facts_kinds}
                if published is not None:
                    pointer = writer.publish(published, expected_parent=staged.release_id,
                                             expected_parent_sha256=staged.sha256,
                                             verify_unchanged=False)
            sample_binding = {"market_release": {"root": ".", "release_id": pointer["release_id"],
                                                 "manifest_sha256": pointer["sha256"]}}
            atomic_write(stage / "SAMPLE.json", canonical({**receipt, "binding": sample_binding,
                                                           "counts": dict(by_table), "empty_scopes": missing}))
            require(not out.exists(), "SAMPLE_DESTINATION", "Destination already exists")
            stage.rename(out)
    portable_manifest = {**sample_binding["market_release"], "root": str(out)}
    return {**receipt, "binding": {"market_release": portable_manifest}, "destination": str(out),
            "counts": dict(by_table), "empty_scopes": missing}
