"""Append normalized public observations to an isolated or categorized CMES release chain."""

from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sqlite3

import pandas as pd

from ashare_data.core.model import require
from ashare_data.financials import tables as ft
from ashare_data.providers.cmes import native_security
from ashare_data.providers.daily_sources import session_labels
from ashare_data.providers.eastmoney_minute import SOURCE as EASTMONEY_MINUTE, SERIES as EASTMONEY_SERIES
from ashare_data.storage import daily_metadata
from ashare_data.storage.daily_increment import (
    COMPLETE_COVERAGE,
    FINAL_JOBS,
    IncrementStore,
    release_observed_dates,
    resolve_base_release,
)
from ashare_data.storage.market_release import (
    FIELDS,
    MarketRelease,
    ReleaseWriter,
    atomic_write,
    canonical,
    connection,
    sha_file,
    sql_literal,
)

VERSION = "ad-free-daily-candidate.v1"
COMPACT_THRESHOLD_BYTES = 2 * 1024**3
_STAGING_COMPACTION_CONTRACT = "retained_cmes_staging_metadata"
_CONSUMER_SELECTION_TABLES = (
    "reference.cmes_company",
    "corporate_action.cmes_ipo",
    "corporate_action.events",
)


class CandidateWriter(ReleaseWriter):
    def __init__(self, root, store):
        self.store = store
        super().__init__(
            root,
            budget_bytes=store.config["budget_bytes"],
            free_reserve_bytes=store.config["free_reserve_bytes"],
        )

    def budget(self):
        return self.store.budget()


def input_identity(store, day):
    digest = hashlib.sha256(canonical(dict(day=day, schema=VERSION, config=store.config)))
    for query in (
        "SELECT source,frequency,security,trade_date,label_at,row_hash,asset_id,source_row FROM observations WHERE trade_date=? ORDER BY source,frequency,security,label_at,row_hash",
        "SELECT security,kind,state,body FROM coverage WHERE day=? ORDER BY security,kind",
        "SELECT security,source,row_hash,body FROM factors WHERE day=? ORDER BY security,source,row_hash",
        "SELECT security,expected_state,source FROM scopes WHERE day=? ORDER BY security",
    ):
        for row in store.db.execute(query, (day,)):
            digest.update(canonical(list(row)))
            digest.update(b"\n")
    return digest.hexdigest()


def gap_summary(store, days=None):
    if days is None:
        days = [r[0] for r in store.db.execute("SELECT DISTINCT day FROM scopes ORDER BY day")]
    daily_completed, daily_gaps = [], {}
    minute_cmes_days, minute_captured_days, minute_expired_days, minute_other_gaps = [], {}, {}, {}
    rows_out = []
    for day in sorted(days):
        for kind in ("daily", "minute", "factor"):
            grouped = store.db.execute(
                "SELECT state, count(*), coalesce(sum(observed_count), 0) "
                "FROM coverage WHERE day=? AND kind=? GROUP BY state ORDER BY state",
                (day, kind),
            ).fetchall()
            states = {r[0]: {"securities": r[1], "observed_rows": r[2]} for r in grouped}
            for state, info in states.items():
                rows_out.append(
                    (
                        day,
                        kind,
                        state,
                        info["securities"],
                        info["observed_rows"],
                        canonical(info).decode(),
                    )
                )
            if kind == "daily":
                unresolved = {
                    s: info["securities"]
                    for s, info in states.items()
                    if s not in COMPLETE_COVERAGE
                }
                if states and not unresolved:
                    daily_completed.append(day)
                elif unresolved:
                    daily_gaps[day] = unresolved
            elif kind == "minute":
                if set(states) <= {"baseline_covered", "not_applicable"} and states:
                    minute_cmes_days.append(day)
                if "window_expired" in states:
                    minute_expired_days[day] = states["window_expired"]["securities"]
                captured = {
                    s: info["securities"]
                    for s, info in states.items()
                    if s in {"complete", "partial", "suspended"}
                }
                if captured:
                    minute_captured_days[day] = captured
                other = {
                    s: info["securities"]
                    for s, info in states.items()
                    if s not in (COMPLETE_COVERAGE | {"partial", "window_expired"})
                }
                if other:
                    minute_other_gaps[day] = other
    return (
        dict(
            schema="ad-free-daily-gap-summary.v1",
            generated_at=datetime.now(timezone.utc).isoformat(),
            days=sorted(days),
            daily_completed_days=daily_completed,
            daily_unresolved_gaps=daily_gaps,
            minute_cmes_baseline_days=minute_cmes_days,
            minute_captured_days=minute_captured_days,
            minute_window_expired_days=minute_expired_days,
            minute_unresolved_gaps=minute_other_gaps,
            window_expired_policy="explicit gap; rolling public 1m window cannot reconstruct expired historical sessions without CMES raw packages",
        ),
        rows_out,
    )


def clone_baseline(base, output):
    """Hard-link only immutable objects; do not copy the historical price library."""
    root = Path(output)
    for name in ("objects", "releases", "work"):
        (root / name).mkdir(parents=True, exist_ok=True)
    for number in range(1, base.release_id + 1):
        release = MarketRelease(base.root, number)
        manifest = release.manifest
        objects = [manifest["metadata"], *manifest["files"], *manifest.get("evidence", [])]
        if manifest.get(daily_metadata.CONTRACT):
            objects.append(manifest[daily_metadata.CONTRACT]["object"])
        if manifest.get("native_macro_metadata"):
            objects.append(manifest["native_macro_metadata"])
        objects.extend(x["data"] for x in manifest.get("eastmoney_block_trades", []))
        for obj in objects:
            source = release.verify(obj)
            target = root / obj["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                require(sha_file(target) == obj["sha256"], "INCREMENT_OBJECT", "Existing baseline link differs")
            else:
                try:
                    os.link(source, target)
                except OSError as error:
                    raise ValueError("Candidate must share the baseline filesystem for no-copy links") from error
        atomic_write(
            root / "releases" / f"{number:08d}.json",
            (base.root / "releases" / f"{number:08d}.json").read_bytes(),
        )
    # Post-publication admission is intentionally separate from manifests. Preserve the
    # existing readback receipts for the candidate's already-cloned frozen lineage.
    for name, identities in (
        ("block-trade-admission", [x["capture_id"] for x in base.manifest.get("eastmoney_block_trades", [])]),
        ("native-macro-admission", [x["bundle_id"]
            for chain in base.manifest.get("native_macro_sources", {}).get("chains", {}).values()
            for x in chain["bundles"]]),
    ):
        for identity in identities:
            receipt = base.root / name / (identity + ".json")
            if receipt.is_file():
                target = root / name / receipt.name
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(target, receipt.read_bytes())
    atomic_write(
        root / "CURRENT.json",
        canonical(
            dict(
                schema=base.manifest["schema"],
                release_id=base.release_id,
                manifest=f"releases/{base.release_id:08d}.json",
                sha256=base.sha256,
            )
        ),
    )


def _copy_parent_metadata(parent, target_path, *, compact_staging=True):
    target_path.unlink(missing_ok=True)
    source_size = parent.metadata_path.stat().st_size
    compacted_from = None
    db = sqlite3.connect(target_path, uri=True)
    try:
        delta = daily_metadata.overlay_path(parent, verify_digest=True)
        # Explicit descriptor opens the immutable base only; TEMP overlay views are not
        # preserved by SQLite backup. Replay its small delta after materializing the base.
        with parent.metadata(parent.manifest["metadata"]) as src:
            # The inherited receipt marks a base whose CMES import staging rows were
            # already discarded. Later increments add market data, not import staging.
            if (not compact_staging or source_size <= COMPACT_THRESHOLD_BYTES
                    or src.execute("SELECT 1 FROM release_contracts WHERE name=?",
                                   (_STAGING_COMPACTION_CONTRACT,)).fetchone()):
                src.backup(db, pages=65536)
            else:
                compacted_from = dict(
                    release_id=parent.release_id,
                    manifest_sha256=parent.sha256,
                    metadata=parent.manifest["metadata"],
                    retained_tables="all registry/financial/consumer tables; omitted only cmes_rejections and non-consumer cmes_business_selection/conflicts",
                )
                _compact_parent_tables(src, db)
        if delta is not None:
            daily_metadata.fold(db, delta)
        return db, compacted_from
    except Exception:
        db.close()
        target_path.unlink(missing_ok=True)
        raise


def _compact_parent_tables(source, db):
    db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA page_size=4096;")
    for name, ddl in source.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ):
        db.execute(ddl)
        if name == "cmes_rejections":
            continue
        if name in {"cmes_business_selection", "cmes_business_conflicts"}:
            marks = ",".join("?" for _ in _CONSUMER_SELECTION_TABLES)
            cursor = source.execute(
                f'SELECT * FROM "{name}" WHERE table_name IN ({marks})',
                _CONSUMER_SELECTION_TABLES,
            )
        else:
            cursor = source.execute(f'SELECT * FROM "{name}"')
        while batch := cursor.fetchmany(8192):
            placeholders = ",".join("?" for _ in batch[0])
            db.executemany(f'INSERT INTO "{name}" VALUES ({placeholders})', batch)
    for _, ddl in source.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL ORDER BY name"
    ):
        db.execute(ddl)
    db.commit()


def _table_columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


def _insert_identifier(db, security, instrument_id, digest):
    cols = _table_columns(db, "release_identifiers")
    if "identifier_id" in cols:
        ident = ft.identity("identifier", "venue_equity_code", security, instrument_id, digest)
        db.execute(
            "INSERT INTO release_identifiers VALUES(?,?,?,?,?,?,?,?)",
            (ident, security, instrument_id, "venue_equity_code", None, None, "unknown", digest),
        )
    else:
        db.execute(
            "INSERT INTO release_identifiers VALUES(?,?,?,?,?,?,?)",
            (
                security,
                instrument_id,
                "venue_equity_code",
                None,
                None,
                "source membership; exchange code validity unknown",
                digest,
            ),
        )


def _insert_batch(db, batch_id, digest, release_id, contract):
    cols = _table_columns(db, "data_batches")
    mapping_sha = hashlib.sha256(canonical(contract)).hexdigest()
    builder_sha = sha_file(__file__)
    values_by_col = {
        "batch_id": batch_id,
        "batch_key": digest,
        "release_id": release_id,
        "builder_sha256": builder_sha,
        "parser_sha256": builder_sha,
        "mapping_sha256": mapping_sha,
        "body": canonical(contract).decode(),
    }
    ordered_cols = [c for c in cols if c in values_by_col]
    db.execute(
        f"INSERT INTO data_batches({','.join(ordered_cols)}) VALUES({','.join('?' for _ in ordered_cols)})",
        [values_by_col[c] for c in ordered_cols],
    )


def metadata(store, parent, writer, days, digest, batch_id, *, compact_staging=True, offline_import=None):
    days = [days] if isinstance(days, str) else sorted(days)
    path = writer.work / "increment-metadata.sqlite3"
    db, compacted_from = _copy_parent_metadata(parent, path, compact_staging=compact_staging)
    db.executescript(
        """
    CREATE TABLE IF NOT EXISTS increment_coverage(day TEXT,security TEXT,kind TEXT,state TEXT,
      observed_count INTEGER,body TEXT,PRIMARY KEY(day,security,kind));
    CREATE TABLE IF NOT EXISTS increment_factors(day TEXT,security TEXT,source TEXT,row_hash TEXT,body TEXT,
      PRIMARY KEY(day,security,source,row_hash));
    CREATE TABLE IF NOT EXISTS increment_instruments(security TEXT PRIMARY KEY,body TEXT);
    CREATE TABLE IF NOT EXISTS increment_capture_requests(request_id TEXT PRIMARY KEY,asset_id TEXT,body TEXT);
    CREATE TABLE IF NOT EXISTS increment_rejections(day TEXT,security TEXT,kind TEXT,asset_id TEXT,
      source_row INTEGER,reason TEXT,native TEXT,PRIMARY KEY(day,security,kind,asset_id,source_row));
    CREATE TABLE IF NOT EXISTS increment_day_gaps(day TEXT,kind TEXT,state TEXT,
      security_count INTEGER,observed_rows INTEGER,body TEXT,PRIMARY KEY(day,kind,state));
    """
    )
    if compacted_from is not None:
        db.execute(
            "INSERT OR IGNORE INTO release_contracts VALUES(?,?)",
            (_STAGING_COMPACTION_CONTRACT, canonical(compacted_from).decode()),
        )
    for row in store.db.execute("SELECT * FROM instruments ORDER BY instrument_id"):
        old = db.execute(
            "SELECT instrument_id FROM release_identifiers WHERE security=?", (row["security"],)
        ).fetchone()
        require(
            old is None or old[0] == row["instrument_id"],
            "INCREMENT_IDENTITY",
            "Stable identity differs from baseline",
        )
        if old is None:
            db.execute(
                "INSERT INTO release_instruments VALUES(?,?,?,?,?,?)",
                (
                    row["instrument_id"],
                    row["security"],
                    row["name"],
                    "provider identifier; issuer lineage unverified",
                    {"SH": "XSHG", "SZ": "XSHE", "BJ": "BJ"}[row["venue"]],
                    json.loads(row["body"]).get("asset_class", "equity"),
                ),
            )
            _insert_identifier(db, row["security"], row["instrument_id"], digest)
        if offline_import is None:
            db.execute(
                "INSERT OR REPLACE INTO increment_instruments VALUES(?,?)",
                (row["security"], canonical(dict(row)).decode()),
            )
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='calendar'").fetchone():
        cal_cols = _table_columns(db, "calendar")
        for (open_day,) in store.db.execute(
            "SELECT day FROM calendar WHERE is_open=1 AND day<=? ORDER BY day", (max(days),)
        ):
            if len(cal_cols) == 3:
                db.execute("INSERT OR IGNORE INTO calendar VALUES(?,?,NULL)", (open_day, "baostock"))
            elif len(cal_cols) == 2:
                db.execute("INSERT OR IGNORE INTO calendar VALUES(?,?)", (open_day, "baostock"))
    used_assets = set()
    for day in days:
        for table in ("coverage", "factors", "rejections"):
            for row in store.db.execute("SELECT * FROM " + table + " WHERE day=?", (day,)):
                db.execute(
                    "INSERT OR REPLACE INTO increment_"
                    + table
                    + " VALUES("
                    + ",".join("?" for _ in row)
                    + ")",
                    tuple(row),
                )
        used_assets.update(
            r[0]
            for r in store.db.execute(
                "SELECT DISTINCT asset_id FROM observations WHERE trade_date=? "
                "UNION SELECT asset_id FROM rejections WHERE day=?",
                (day, day),
            )
        )
        for table in ("coverage", "factors"):
            for (body,) in store.db.execute("SELECT body FROM " + table + " WHERE day=?", (day,)):
                asset = json.loads(body).get("source_asset_id")
                if asset:
                    used_assets.add(asset)
        scope_path = store.root / "runs" / day / "universe.json"
        if scope_path.exists():
            used_assets.update(
                r["sha256"] for r in json.loads(scope_path.read_bytes())["receipts"]
            )
        batch_path = store.root / "runs" / day / "baostock-index.json"
        if batch_path.exists():
            used_assets.update(
                r["capture_sha256"] for r in json.loads(batch_path.read_bytes()).values()
            )
        accounting_path = store.root / "runs" / day / "baostock-accounting.json"
        if accounting_path.exists():
            db.execute(
                "INSERT OR REPLACE INTO release_contracts VALUES(?,?)",
                ("free_daily_input_accounting_" + day, accounting_path.read_text()),
            )
    used_assets.discard(None)
    for asset in sorted(used_assets):
        row = store.db.execute("SELECT body FROM captures WHERE sha256=?", (asset,)).fetchone()
        if row is None and db.execute("SELECT 1 FROM source_assets WHERE asset_id=?", (asset,)).fetchone():
            continue
        require(row is not None, "INCREMENT_LINEAGE", "Observation has no retained source capture")
        db.execute("INSERT OR IGNORE INTO source_assets VALUES(?,?)", (asset, row[0]))
        db.execute("INSERT OR IGNORE INTO batch_inputs VALUES(?,?)", (batch_id, asset))
        for request in store.db.execute("SELECT * FROM capture_requests WHERE asset_id=?", (asset,)):
            db.execute("INSERT OR IGNORE INTO increment_capture_requests VALUES(?,?,?)", tuple(request))
    if offline_import is not None:
        contract = dict(
            schema="ad-offline-bar-import.v1",
            input_identity=offline_import,
            trade_dates=days,
            source="cmes",
            mutation="append missing keys or replace a partial public minute day with a complete CMES day",
        )
        _insert_batch(db, batch_id, digest, parent.release_id + 1, contract)
        if store.db.execute("SELECT 1 FROM observations WHERE frequency='1m' LIMIT 1").fetchone():
            db.execute(
                "INSERT OR IGNORE INTO series_contracts VALUES(7,?)",
                (canonical(dict(source="cmes", table="bars_1m", frequency_minutes=1,
                                price_basis="raw", volume_unit="share", amount_unit="CNY")).decode(),),
            )
            selection = db.execute(
                "SELECT body FROM release_contracts WHERE name='minute_selection'"
            ).fetchone()
            selection = json.loads(selection[0]) if selection else {"sources": {}, "canonical_series": []}
            require(selection["sources"].get("cmes", 7) == 7, "OFFLINE_SERIES",
                    "Existing CMES minute selection has a different series")
            selection["sources"]["cmes"] = 7
            if 7 not in selection["canonical_series"]:
                selection["canonical_series"].append(7)
            db.execute("INSERT OR REPLACE INTO release_contracts VALUES('minute_selection',?)",
                       (canonical(selection).decode(),))
        db.commit()
        return db, path, contract, {}
    gaps, gap_rows = gap_summary(store)
    for gap_row in gap_rows:
        db.execute("INSERT OR REPLACE INTO increment_day_gaps VALUES(?,?,?,?,?,?)", gap_row)
    db.execute(
        "INSERT OR REPLACE INTO release_contracts VALUES('free_daily_gap_summary',?)",
        (canonical(gaps).decode(),),
    )
    contract = dict(
        schema=VERSION,
        source_priority=["cmes", *store.config["daily_sources"]],
        source_selection="priority at first successful collection; completed security/day choice is frozen, later captures do not replace it",
        raw_prices=True,
        volume_unit="share",
        amount_unit="CNY",
        sohu_volume_precision="rounded source lots multiplied by 100",
        minute_label_timezone="Asia/Shanghai",
        interval_semantics="source labels, unverified boundaries",
        factor_policy="native source observations; incompatible or unverified cross-source bases never concatenated",
        historical_pit=False,
        input_identity=digest,
        trade_date=days[-1] if len(days) == 1 else None,
        trade_dates=days,
    )
    _insert_batch(db, batch_id, digest, parent.release_id + 1, contract)
    db.execute(
        "INSERT OR REPLACE INTO release_contracts VALUES('free_daily_increment',?)",
        (canonical(contract).decode(),),
    )
    if store.config.get("benchmark_securities"):
        contract["source_priority"] = list(dict.fromkeys([*contract["source_priority"], "tencent"]))
    daily_contract = json.loads(
        db.execute("SELECT body FROM series_contracts WHERE series_id=1").fetchone()[0]
    )
    daily_contract.update(
        source="release_pinned_selection",
        sources=contract["source_priority"],
        source_transition="after each baseline security's observed daily end only",
        source_mapping_contract="free_daily_increment",
    )
    db.execute(
        "UPDATE series_contracts SET body=? WHERE series_id=1",
        (canonical(daily_contract).decode(),),
    )
    db.execute(
        "INSERT OR REPLACE INTO series_contracts VALUES(6,?)",
        (
            canonical(
                dict(
                    source="sina",
                    table="bars_1m",
                    frequency="1m",
                    frequency_minutes=1,
                    asset_class="equity",
                    price_basis="raw",
                    volume_unit="share",
                    amount_unit="CNY",
                    label_role="unknown",
                    timezone="Asia/Shanghai",
                    source_window=store.config["minute_window"],
                )
            ).decode(),
        ),
    )
    selection = db.execute(
        "SELECT body FROM release_contracts WHERE name='minute_selection'"
    ).fetchone()
    selection = json.loads(selection[0]) if selection else {"sources": {}, "canonical_series": []}
    selection["sources"]["sina"] = 6
    if 6 not in selection["canonical_series"]:
        selection["canonical_series"].append(6)
    if store.db.execute("SELECT 1 FROM observations WHERE source=? AND frequency='1m' LIMIT 1",
                        (EASTMONEY_MINUTE,)).fetchone():
        prior = db.execute("SELECT body FROM series_contracts WHERE series_id=?", (EASTMONEY_SERIES,)).fetchone()
        require(prior is None or (json.loads(prior[0]).get("source") == EASTMONEY_MINUTE
                                  and json.loads(prior[0]).get("table") == "bars_1m"),
                "INCREMENT_SERIES_CONFLICT", "Eastmoney minute series ID is assigned to a different contract")
        require(selection["sources"].get(EASTMONEY_MINUTE, EASTMONEY_SERIES) == EASTMONEY_SERIES,
                "INCREMENT_SERIES_CONFLICT", "Existing Eastmoney minute series needs explicit migration")
        db.execute(
            "INSERT OR IGNORE INTO series_contracts VALUES(?,?)",
            (EASTMONEY_SERIES, canonical(dict(
                source=EASTMONEY_MINUTE, table="bars_1m", frequency_minutes=1,
                price_basis="raw", volume_unit="share", amount_unit="CNY",
                label_role="unknown", timezone="Asia/Shanghai", whole_day_fallback=True,
            )).decode()),
        )
        selection["sources"][EASTMONEY_MINUTE] = EASTMONEY_SERIES
        if EASTMONEY_SERIES not in selection["canonical_series"]:
            selection["canonical_series"].append(EASTMONEY_SERIES)
    db.execute(
        "INSERT OR REPLACE INTO release_contracts VALUES('minute_selection',?)",
        (canonical(selection).decode(),),
    )
    db.commit()
    return db, path, contract, gaps


def _update_daily_summary(meta, combined_files, changed=None):
    cols = _table_columns(meta, "release_daily_summary")
    has_series = "series_id" in cols
    if changed is None:
        meta.execute("DELETE FROM release_daily_summary")
    elif has_series:
        meta.executemany("DELETE FROM release_daily_summary WHERE instrument_id=? AND series_id=?", changed)
    else:
        meta.executemany("DELETE FROM release_daily_summary WHERE instrument_id=?", {(i,) for i, _ in changed})
    changed_ids = {(i,) for i, _ in changed} if changed is not None and not has_series else None
    by_key = {}
    for item in combined_files:
        if item["table"] != "bars_1d":
            continue
        instrument_series = (item["instrument_id"], item["series_id"])
        key = instrument_series if has_series else (instrument_series[0],)
        if changed is not None and (instrument_series not in changed if has_series else key not in changed_ids):
            continue
        by_key.setdefault(key, []).append(item)
    for key, rows in sorted(by_key.items()):
        total_rows = sum(r["rows"] for r in rows)
        first = min(r["first_date"] for r in rows)
        last = max(r["last_date"] for r in rows)
        if has_series:
            meta.execute(
                "INSERT INTO release_daily_summary VALUES(?,?,?,?,?,?)",
                (key[0], key[1], "release-selected", total_rows, first, last),
            )
        else:
            meta.execute(
                "INSERT INTO release_daily_summary VALUES(?,?,?,?,?)",
                (key[0], "release-selected", total_rows, first, last),
            )


def build_candidate(root, day, output):
    store = IncrementStore(root)
    output = Path(output).expanduser().resolve()
    try:
        binding = store.config.get("base_release")
        require(binding is not None, "INCREMENT_BASE", "Select a frozen CMES baseline")
        base = resolve_base_release(binding, require_mounted=True)
        require(bool(base.manifest.get("cmes")), "INCREMENT_BASE", "The baseline must explicitly identify CMES inputs")
        require(
            output != store.root
            and not base.root.is_relative_to(output)
            and not output.is_relative_to(base.root),
            "INCREMENT_OUTPUT",
            "Use a separate candidate directory",
        )
        require(
            output.is_relative_to(store.root / "candidates"),
            "INCREMENT_OUTPUT",
            "Keep candidate output inside this increment root's candidates directory",
        )
        marker = output / "INCREMENT-CANDIDATE.json"
        identity = dict(schema=VERSION, updater_root=str(store.root), baseline=binding)
        if output.exists() and any(output.iterdir()):
            require(
                marker.is_file() and json.loads(marker.read_bytes()) == identity,
                "INCREMENT_OUTPUT",
                "Output is not owned by this candidate workflow",
            )
        output.mkdir(parents=True, exist_ok=True)
        with store.writer(), CandidateWriter(output, store) as writer:
            store.register_request_cache(day)
            if not marker.exists():
                atomic_write(marker, canonical(identity))
            if not (output / "CURRENT.json").exists():
                clone_baseline(base, output)
            parent = MarketRelease(output)
            digest = input_identity(store, day)
            if parent.manifest.get("free_daily_updates", {}).get(day) == digest:
                return dict(parent.receipt(), unchanged=True)
            require(
                store.db.execute("SELECT 1 FROM scopes WHERE day=?", (day,)).fetchone() is not None,
                "INCREMENT_SCOPE",
                "No collected daily scope",
            )
            with parent.metadata() as db:
                batch_id = db.execute("SELECT coalesce(max(batch_id),0)+1 FROM data_batches").fetchone()[0]
            meta, meta_path, contract, gaps = metadata(
                store, parent, writer, [day], digest, batch_id, compact_staging=False
            )
            try:
                current_files = list(parent.files)
                base_present = release_observed_dates(base, start_date=day, end_date=day)
                parent_present = release_observed_dates(parent, start_date=day, end_date=day)
                counts = Counter(
                    input_rows=0,
                    adopted=0,
                    equal_duplicate=0,
                    resolved_unused=0,
                    quarantined=0,
                    format_rejected=0,
                )
                groups = store.db.execute(
                    "SELECT frequency,security FROM observations WHERE trade_date=? GROUP BY frequency,security ORDER BY frequency,security",
                    (day,),
                ).fetchall()
                priority = {
                    source: n for n, source in enumerate(["cmes", *store.config["daily_sources"]])
                }
                scoped_incoming = []
                written_objects = {}
                evict_days = set()
                with closing(connection(writer.work / "spill", memory="512MB", threads=1)) as c:
                    for group_number, (frequency, security) in enumerate(groups, 1):
                        instrument_id = int(
                            store.db.execute(
                                "SELECT instrument_id FROM instruments WHERE security=?", (security,)
                            ).fetchone()[0]
                        )
                        raw = [
                            dict(r)
                            for r in store.db.execute(
                                "SELECT * FROM observations WHERE frequency=? AND security=? AND trade_date=? ORDER BY source,label_at,row_hash",
                                (frequency, security, day),
                            )
                        ]
                        counts["input_rows"] += len(raw)
                        table = "bars_1d" if frequency == "1d" else "bars_1m"
                        base_covered = (
                            base_present["bars_1d"]
                            if table == "bars_1d"
                            else base_present["complete_1m"]
                        )
                        if (instrument_id, day) in base_covered:
                            counts["resolved_unused"] += len(raw)
                            continue
                        accepted = _select_day_rows(raw, frequency, priority, counts)
                        if not accepted:
                            continue
                        series = _series_for(frequency, accepted[0]["source"])
                        existing_series = parent_present["series_by_key"].get(
                            (table, instrument_id, day), set()
                        )
                        replace_partial = _replace_partial_minute(
                            parent_present, instrument_id, day, series, existing_series, accepted)
                        if replace_partial:
                            evict_days.update(("bars_1m", superseded, instrument_id, day)
                                              for superseded in _evicted_minute_series(series, existing_series))
                        elif existing_series and series not in existing_series and not replace_partial:
                            counts["resolved_unused"] += len(accepted)
                            continue
                        c.register("incoming_rows", pd.DataFrame(accepted))
                        casts = ",".join(
                            k
                            + "::"
                            + ("BIGINT" if k == "volume_shares" else "DECIMAL(38,12)")
                            + " AS "
                            + k
                            for k in FIELDS
                        )
                        c.execute(
                            "CREATE OR REPLACE TEMP TABLE incoming AS SELECT ?::INTEGER AS series_id,?::INTEGER AS instrument_id,"
                            "trade_date::DATE AS trade_date,NULLIF(label_at,'')::TIMESTAMPTZ AS label_at,"
                            + casts
                            + ","
                            "?::INTEGER AS batch_id,\"source\"::VARCHAR AS \"source\",asset_id::VARCHAR AS source_asset_id,"
                            "NULL::VARCHAR AS source_member,source_row::BIGINT AS source_row,"
                            "asset_id::VARCHAR AS response_id,observed_at::VARCHAR AS observed_at,"
                            "NULL::VARCHAR AS historical_available_at,tradestatus::VARCHAR AS tradestatus,"
                            "is_st::VARCHAR AS is_st,row_hash::VARCHAR AS row_hash,row_hash::VARCHAR AS source_locator_hash,"
                            "?::VARCHAR AS source_symbol FROM incoming_rows",
                            [series, instrument_id, batch_id, native_security(security)],
                        )
                        c.unregister("incoming_rows")
                        key = (table, series, instrument_id)
                        old_chunks = [
                            x
                            for x in current_files
                            if (x["table"], x["series_id"], x["instrument_id"]) == key
                        ]
                        if old_chunks:
                            union_prev = " UNION ALL BY NAME ".join(
                                "SELECT * FROM " + _chunk_sql(parent.verify(ch), ch)
                                for ch in old_chunks
                            )
                            c.execute(
                                "CREATE OR REPLACE TEMP TABLE previous AS SELECT * FROM ("
                                + union_prev
                                + ")"
                            )
                        else:
                            c.execute(
                                "CREATE OR REPLACE TEMP TABLE previous AS SELECT * FROM incoming WHERE false"
                            )
                        join = "i.trade_date=p.trade_date" + (
                            " AND i.label_at=p.label_at" if frequency == "1m" else ""
                        )
                        equal = " AND ".join(
                            "i." + col + " IS NOT DISTINCT FROM p." + col for col in FIELDS
                        )
                        overlap, same = c.execute(
                            "SELECT count(*),count(*) FILTER(WHERE "
                            + equal
                            + ") FROM incoming i JOIN previous p ON "
                            + join
                        ).fetchone()
                        counts["equal_duplicate"] += same
                        counts["quarantined"] += overlap - same
                        c.execute(
                            "CREATE OR REPLACE TEMP TABLE additions AS SELECT i.* FROM incoming i WHERE NOT EXISTS(SELECT 1 FROM previous p WHERE "
                            + join
                            + ")"
                        )
                        added = c.execute("SELECT count(*) FROM additions").fetchone()[0]
                        counts["adopted"] += added
                        if not added:
                            continue
                        use_scoped = (
                            writer.categorized
                            or replace_partial
                            or len(old_chunks) > 1
                            or any("scope_start" in ch for ch in old_chunks)
                        )
                        if use_scoped:
                            add_query = "SELECT * FROM additions ORDER BY trade_date,label_at"
                            table_tag = ("market." + table) if writer.categorized else None
                            obj = writer.parquet(
                                c,
                                add_query,
                                [],
                                f"increment-{table}-{series}-{instrument_id}-{day}",
                                table=table_tag,
                            )
                            written_objects[obj["path"]] = obj["bytes"]
                            scoped_incoming.append(
                                dict(
                                    obj,
                                    table=table,
                                    series_id=series,
                                    instrument_id=instrument_id,
                                    rows=added,
                                    first_date=day,
                                    last_date=day,
                                    scope_start=day,
                                    scope_end=day,
                                    duplicate_keys=0,
                                )
                            )
                        else:
                            query = "SELECT * FROM (SELECT * FROM previous UNION ALL BY NAME SELECT * FROM additions) ORDER BY trade_date,label_at"
                            obj = writer.parquet(c, query, [], f"increment-{series}-{instrument_id}")
                            size, first, last = c.execute(
                                "SELECT count(*),min(trade_date),max(trade_date) FROM (" + query + ")"
                            ).fetchone()
                            current_files = [
                                x
                                for x in current_files
                                if (x["table"], x["series_id"], x["instrument_id"]) != key
                            ]
                            current_files.append(
                                dict(
                                    obj,
                                    table=table,
                                    series_id=series,
                                    instrument_id=instrument_id,
                                    rows=size,
                                    first_date=str(first),
                                    last_date=str(last),
                                    duplicate_keys=0,
                                )
                            )
                        if group_number % 100 == 0:
                            writer.budget()
                            print(
                                json.dumps(
                                    dict(
                                        event="candidate_progress",
                                        groups=group_number,
                                        total=len(groups),
                                    )
                                ),
                                flush=True,
                            )
                    if scoped_incoming or evict_days:
                        current_files = _merge_bar_scopes(
                            parent,
                            scoped_incoming,
                            c,
                            writer,
                            written_objects=written_objects,
                            evict_days=evict_days,
                            base_files=current_files,
                        )
                    current_files.sort(
                        key=lambda x: (
                            x["table"],
                            x["series_id"],
                            x["instrument_id"],
                            x.get("scope_start", x["first_date"]),
                        )
                    )
                    _update_daily_summary(meta, current_files, {
                        (item["instrument_id"], item["series_id"])
                        for item in scoped_incoming if item["table"] == "bars_1d"
                    })
                    meta.commit()
                manifest = dict(parent.manifest)
                manifest.pop(daily_metadata.CONTRACT, None)
            finally:
                meta.close()
            manifest.update(
                metadata=writer.object(meta_path, "sqlite3"),
                files=current_files,
                input_dispositions={
                    **parent.manifest["input_dispositions"],
                    "free_update_" + digest: dict(counts),
                },
                free_daily_updates={**parent.manifest.get("free_daily_updates", {}), day: digest},
                free_daily_contract=contract,
                free_daily_gap_summary=gaps,
                free_input_accounting_scope="normalized candidate observations; raw input dispositions retained per security/day in increment_coverage",
                free_daily_coverage=store.report(day),
            )
            writer.publish(manifest, expected_parent=parent.release_id, verify_unchanged=False)
            return dict(
                MarketRelease(output).receipt(),
                unchanged=False,
                input_dispositions=dict(counts),
                factors_rebased_to_cmes=False,
                default_changed=False,
            )
    finally:
        store.close()


def _norm_bar_key(frequency, label_val):
    if frequency == "1d" or not label_val:
        return ""
    if hasattr(label_val, "astimezone"):
        return label_val.astimezone(timezone.utc).isoformat()
    return datetime.fromisoformat(str(label_val)).astimezone(timezone.utc).isoformat()


def _series_for(frequency, source):
    return 1 if frequency == "1d" else {"cmes": 7, EASTMONEY_MINUTE: EASTMONEY_SERIES}.get(source, 6)


@lru_cache(maxsize=32)
def _regular_minute_labels(day):
    return frozenset(session_labels(day))


def _regular_minute_count(rows, day):
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Asia/Shanghai")
    labels = set()
    for row in rows:
        if row["label_at"]:
            local = datetime.fromisoformat(str(row["label_at"])).astimezone(zone)
            labels.add(local.strftime("%Y-%m-%d %H:%M:%S"))
    return len(labels & _regular_minute_labels(day))


def _replace_partial_minute(observed, instrument, day, series, existing, rows):
    """A cross-source repair replaces a partial day, never fills its holes."""
    present = observed["partial_1m"].get((instrument, day))
    if present is None:
        return False
    if existing == {EASTMONEY_SERIES} and series in {6, 7}:
        return _regular_minute_count(rows, day) == 240
    if existing == {6} and series in {7, EASTMONEY_SERIES}:
        incoming = _regular_minute_count(rows, day)
        return incoming > present if series == 7 else incoming == 240
    return False


def _evicted_minute_series(series, existing):
    # Preserve explicit Sina reads beneath a complete Eastmoney replacement.
    # All other eligible repairs must evict the superseded partial series.
    return existing if series != EASTMONEY_SERIES else ()


def _select_day_rows(raw, frequency, priority, counts):
    if frequency == "1m":
        by_source = {}
        for row in raw:
            key = _norm_bar_key("1m", row["label_at"])
            by_source.setdefault(row["source"], {}).setdefault(key, []).append(row)
        if not by_source:
            return []
        valid = {
            source: [rows[0] for rows in labels.values() if len(rows) == 1]
            for source, labels in by_source.items()
        }
        def rank(source):
            rows = valid[source]
            regular = _regular_minute_count(rows, rows[0]["trade_date"]) if rows else 0
            return (not rows, regular < 240, not regular,
                    {"cmes": 0, "sina": 1, EASTMONEY_MINUTE: 2}.get(source, 3),
                    priority.get(source, 99), source)
        candidates = sorted(by_source, key=rank)
        chosen_source = candidates[0]
        for other_source in candidates[1:]:
            counts["resolved_unused"] += sum(len(rows) for rows in by_source[other_source].values())
        counts["quarantined"] += sum(len(rows) for rows in by_source[chosen_source].values() if len(rows) != 1)
        return valid[chosen_source]

    by_label = {}
    for row in raw:
        by_label.setdefault("", []).append(row)
    accepted = []
    for versions in by_label.values():
        versions.sort(key=lambda r: priority.get(r["source"], 99))
        selected = [r for r in versions if r["source"] == versions[0]["source"]]
        if len(selected) != 1:
            counts["quarantined"] += len(versions)
            continue
        accepted.append(selected[0])
        counts["resolved_unused"] += len(versions) - 1
    return accepted


def _chunk_sql(path, item):
    first = item.get("scope_start", item["first_date"])
    last = item.get("scope_end", item["last_date"])
    return (
        "(SELECT * FROM read_parquet("
        + sql_literal(path)
        + ") WHERE instrument_id="
        + str(int(item["instrument_id"]))
        + " AND series_id="
        + str(int(item["series_id"]))
        + " AND trade_date BETWEEN CAST("
        + sql_literal(first)
        + " AS DATE) AND CAST("
        + sql_literal(last)
        + " AS DATE))"
    )


def _segment_dates(dates_sorted, existing_intervals):
    """Split sorted trade_dates so no segment spans across an non-overlapping parent interval."""
    if not dates_sorted:
        return []
    segments = []
    seg_start = seg_end = dates_sorted[0]
    for d in dates_sorted[1:]:
        crossed = any(
            seg_end < start <= d or seg_end <= end < d for start, end in existing_intervals
        )
        if crossed:
            segments.append((seg_start, seg_end))
            seg_start = seg_end = d
        else:
            seg_end = d
    segments.append((seg_start, seg_end))
    return segments


def _slice_descriptor_outside_range(parent, old, cut_start, cut_end, c):
    out = []
    before = (date.fromisoformat(cut_start) - timedelta(days=1)).isoformat()
    after = (date.fromisoformat(cut_end) + timedelta(days=1)).isoformat()
    for slice_start, slice_end in (
        (old.get("scope_start", old["first_date"]), before),
        (after, old.get("scope_end", old["last_date"])),
    ):
        if slice_start > slice_end:
            continue
        sliced = dict(old, scope_start=slice_start, scope_end=slice_end)
        cnt, s_first, s_last = c.execute(
            "SELECT count(*), min(trade_date), max(trade_date) FROM "
            + _chunk_sql(parent.verify(old), sliced)
        ).fetchone()
        if cnt:
            out.append(
                dict(
                    sliced,
                    rows=cnt,
                    first_date=str(s_first),
                    last_date=str(s_last),
                    scope_start=str(s_first),
                    scope_end=str(s_last),
                )
            )
    return out


def _merge_bar_scopes(
    parent, incoming, c, writer, *, written_objects, evict_days=(), base_files=None
):
    """Combine incoming scoped descriptors with parent.files, splitting/merging any interval overlap."""
    touched_keys = {(d["table"], d["series_id"], d["instrument_id"]) for d in incoming} | {
        (t, s, i) for t, s, i, _ in evict_days
    }
    current = []
    for old in parent.files if base_files is None else base_files:
        key = (old["table"], old["series_id"], old["instrument_id"])
        if key in touched_keys and ("scope_start" not in old or "scope_end" not in old):
            old = dict(
                old,
                scope_start=old.get("scope_start", old["first_date"]),
                scope_end=old.get("scope_end", old["last_date"]),
            )
        current.append(old)

    for ev_table, ev_series, ev_iid, ev_day in sorted(evict_days):
        ev_key = (ev_table, ev_series, ev_iid)
        ev_overlap = [
            f
            for f in current
            if (f["table"], f["series_id"], f["instrument_id"]) == ev_key
            and f.get("scope_start", f["first_date"]) <= ev_day
            and f.get("scope_end", f["last_date"]) >= ev_day
        ]
        for old in ev_overlap:
            current.remove(old)
            current.extend(_slice_descriptor_outside_range(parent, old, ev_day, ev_day, c))

    for item in incoming:
        key = (item["table"], item["series_id"], item["instrument_id"])
        overlap = [
            f
            for f in current
            if (f["table"], f["series_id"], f["instrument_id"]) == key
            and f.get("scope_start", f["first_date"]) <= item["scope_end"]
            and f.get("scope_end", f["last_date"]) >= item["scope_start"]
        ]
        if not overlap:
            current.append(item)
            continue
        order_cols = "trade_date,label_at" if item["table"] != "bars_1d" else "trade_date"
        parts = ["SELECT * FROM " + _chunk_sql(writer.root / item["path"], item)]
        for old in overlap:
            parts.append(
                "SELECT * FROM "
                + _chunk_sql(parent.verify(old), old)
                + " WHERE trade_date BETWEEN CAST("
                + sql_literal(item["scope_start"])
                + " AS DATE) AND CAST("
                + sql_literal(item["scope_end"])
                + " AS DATE)"
            )
        merged_sql = "SELECT * FROM (" + " UNION ALL BY NAME ".join(parts) + ") ORDER BY " + order_cols
        table_tag = ("market." + item["table"]) if writer.categorized else None
        merged_obj = writer.parquet(
            c,
            merged_sql,
            [],
            f"range-merge-{item['table']}-{item['series_id']}-{item['instrument_id']}",
            table=table_tag,
        )
        written_objects[merged_obj["path"]] = merged_obj["bytes"]
        n_rows, actual_first, actual_last = c.execute(
            "SELECT count(*), min(trade_date), max(trade_date) FROM (" + merged_sql + ")"
        ).fetchone()
        current.append(
            dict(
                item,
                **merged_obj,
                rows=n_rows,
                first_date=str(actual_first),
                last_date=str(actual_last),
            )
        )
        for old in overlap:
            current.remove(old)
            current.extend(
                _slice_descriptor_outside_range(
                    parent, old, item["scope_start"], item["scope_end"], c
                )
            )
    current.sort(
        key=lambda x: (
            x["table"],
            x["series_id"],
            x["instrument_id"],
            x.get("scope_start", x["first_date"]),
        )
    )
    return current


def publish_increment(
    root,
    *,
    days=None,
    release_root=None,
    compact_staging_metadata=True,
    shard_securities=256,
    free_reserve_bytes=None,
    budget_bytes=None,
    if_mounted=False,
    expected_parent_sha256=None,
    offline_import=None,
):
    """Publish collected daily/minute increments directly onto a categorized or standard MarketRelease."""
    store = IncrementStore(root)
    try:
        binding = store.config.get("base_release")
        target = Path(release_root or (binding["root"] if binding else "")).expanduser()
        require(bool(str(target)), "INCREMENT_BASE", "Specify --release-root or configure base_release")
        if not (target / "CURRENT.json").exists():
            if if_mounted:
                deferred = dict(
                    deferred=True,
                    reason="release_root_unmounted_or_absent",
                    release_root=str(target),
                    at=datetime.now(timezone.utc).isoformat(),
                )
                atomic_write(store.root / "pending-publish.json", canonical(deferred))
                return deferred
            require(False, "INCREMENT_BASE", f"MarketRelease CURRENT.json not found at {target}")
        target = target.resolve()
        require(
            not (target / ".work" / "import.json").exists(),
            "INCREMENT_BOUNDARY",
            "Target MarketRelease has an unfinished CatalogImport checkpoint",
        )
        reserve = (
            store.config["free_reserve_bytes"] if free_reserve_bytes is None else free_reserve_bytes
        )
        cap = max(budget_bytes or 0, 2 * 1024**4)
        with store.writer(), ReleaseWriter(
            target, budget_bytes=cap, free_reserve_bytes=reserve
        ) as writer:
            parent = MarketRelease(target)
            if offline_import is not None and offline_import in parent.manifest.get("offline_bar_imports", {}):
                return dict(parent.receipt(), unchanged=True, already_applied=True, added_rows=0)
            require(
                expected_parent_sha256 is None or parent.sha256 == expected_parent_sha256,
                "MARKET_PARENT_CHANGED",
                "Formal release advanced; preview the offline input again",
            )
            require(
                bool(parent.manifest.get("cmes")),
                "INCREMENT_BASE",
                "Target release must explicitly identify CMES baseline",
            )
            store.seed([])
            published_map = (dict(parent.manifest.get("free_daily_updates", {}))
                             if offline_import is None else {})
            if days is None:
                candidate_days = [
                    r[0] for r in store.db.execute(
                        "SELECT day FROM scopes UNION SELECT day FROM coverage "
                        "WHERE kind='benchmark' AND state IN ('complete','baseline_covered') ORDER BY day"
                    )
                ]
            else:
                candidate_days = sorted(set(days))
            pending_days = []
            day_digests = {}
            for day in candidate_days:
                jobs = store.db.execute("SELECT kind,state FROM jobs WHERE day=?", (day,)).fetchall()
                if not jobs:
                    continue
                unfinished = {kind for kind, state in jobs if state not in FINAL_JOBS}
                if unfinished:
                    # If the minute feed failed, completed daily facts can still be released.
                    # Never publish an empty result or a partially run ordinary collection.
                    if (unfinished != {"minute"} or not store.db.execute(
                            "SELECT 1 FROM jobs WHERE day=? AND kind='minute' AND state='failed' "
                            "AND error='minute source unavailable' LIMIT 1", (day,)).fetchone()
                            or not store.db.execute("SELECT 1 FROM observations WHERE trade_date=? "
                                "AND frequency='1d' LIMIT 1", (day,)).fetchone()):
                        continue
                elif offline_import is None:
                    minute_states = {r[0] for r in store.db.execute(
                        "SELECT DISTINCT state FROM coverage WHERE day=? AND kind='minute'", (day,))}
                    if (minute_states and minute_states <= {"empty_unknown", "not_yet_available",
                                                            "source_unavailable", "quality_gap"}
                            and not store.db.execute("SELECT 1 FROM observations WHERE trade_date=? LIMIT 1",
                                                     (day,)).fetchone()
                            and not store.db.execute("SELECT 1 FROM factors WHERE day=? LIMIT 1", (day,)).fetchone()
                            and not store.db.execute("SELECT 1 FROM coverage WHERE day=? AND kind!='minute' "
                                "AND state IN ('complete','baseline_covered','suspended','not_applicable') LIMIT 1",
                                (day,)).fetchone()):
                        # An empty body is not evidence of suspension or a new market product.
                        continue
                store.register_request_cache(day)
                d = input_identity(store, day)
                if published_map.get(day) != d:
                    pending_days.append(day)
                    day_digests[day] = d
            if not pending_days:
                gaps, _ = gap_summary(store)
                return dict(
                    parent.receipt(),
                    unchanged=True,
                    published_days=[],
                    adopted_days_by_table={"bars_1d": [], "bars_1m": []},
                    gap_summary=gaps,
                )
            batch_digest = hashlib.sha256(
                canonical({"parent": parent.sha256, "days": day_digests, "schema": VERSION})
            ).hexdigest()
            with parent.metadata() as db:
                batch_id = db.execute(
                    "SELECT coalesce(max(batch_id),0)+1 FROM data_batches"
                ).fetchone()[0]
            meta, meta_path, contract, gaps = metadata(
                store,
                parent,
                writer,
                pending_days,
                batch_digest,
                batch_id,
                compact_staging=compact_staging_metadata,
                offline_import=offline_import,
            )
            try:
                observed = release_observed_dates(
                    parent, start_date=min(pending_days), end_date=max(pending_days)
                )
                parent_intervals = {}
                for f in parent.files:
                    if f["table"] in {"bars_1d", "bars_1m"}:
                        parent_intervals.setdefault(
                            (f["table"], int(f["series_id"]), int(f["instrument_id"])), []
                        ).append(
                            (
                                f.get("scope_start", f["first_date"]),
                                f.get("scope_end", f["last_date"]),
                            )
                        )
                counts = Counter(
                    input_rows=0,
                    adopted=0,
                    equal_duplicate=0,
                    resolved_unused=0,
                    quarantined=0,
                    format_rejected=0,
                )
                priority = {
                    source: n for n, source in enumerate(["cmes", *store.config["daily_sources"]])
                }
                ids = dict(store.db.execute("SELECT security,instrument_id FROM instruments"))
                accepted_rows = {"bars_1d": [], "bars_1m": []}
                repaired_gaps = []
                adopted_days_by_table = {"bars_1d": set(), "bars_1m": set()}
                evict_days = set()
                placeholders = ",".join("?" for _ in pending_days)
                groups = store.db.execute(
                    f"SELECT frequency,security,trade_date FROM observations WHERE trade_date IN ({placeholders}) "
                    "GROUP BY frequency,security,trade_date ORDER BY frequency,security,trade_date",
                    pending_days,
                ).fetchall()
                with closing(connection(writer.work / "spill", memory="512MB", threads=2)) as c:
                    for frequency, security, day in groups:
                        table = "bars_1d" if frequency == "1d" else "bars_1m"
                        instrument_id = int(ids[security])
                        observation_query = (
                            "SELECT o.*, s.member AS offline_member FROM observations o "
                            "JOIN offline_source_rows s ON s.row_id=o.rowid"
                            if offline_import is not None else "SELECT * FROM observations"
                        )
                        raw = [
                            dict(r)
                            for r in store.db.execute(
                                observation_query
                                + " WHERE frequency=? AND security=? AND trade_date=? ORDER BY source,label_at,row_hash",
                                (frequency, security, day),
                            )
                        ]
                        counts["input_rows"] += len(raw)
                        day_accepted = _select_day_rows(raw, frequency, priority, counts)
                        if not day_accepted:
                            continue
                        series = _series_for(frequency, day_accepted[0]["source"])
                        existing_series = observed["series_by_key"].get(
                            (table, instrument_id, day), set()
                        )
                        replace_partial = _replace_partial_minute(
                            observed, instrument_id, day, series, existing_series, day_accepted)
                        if offline_import is not None:
                            replace_partial = replace_partial and _regular_minute_count(day_accepted, day) == 240
                        if replace_partial:
                            evict_days.update(("bars_1m", superseded, instrument_id, day)
                                              for superseded in _evicted_minute_series(series, existing_series))
                        elif existing_series and series not in existing_series and not replace_partial:
                            # Never mix providers inside a published security/day.
                            counts["resolved_unused"] += len(day_accepted)
                            continue
                        if series in existing_series:
                            # Same series already has rows on this exact (security, day): reconcile per bar key.
                            old_rows = parent.read(
                                table,
                                security,
                                day if table == "bars_1d" else day + "T00:00:00+08:00",
                                day if table == "bars_1d" else day + "T23:59:59+08:00",
                                series_id=series, reader=c,
                            )
                            from decimal import Decimal

                            def _fvals(rec):
                                return tuple(
                                    None if rec.get(k) is None else Decimal(str(rec[k]))
                                    for k in FIELDS
                                )

                            by_old_key = {}
                            for o in old_rows:
                                by_old_key[_norm_bar_key(frequency, o.get("label_at"))] = _fvals(o)
                            filtered = []
                            for row in day_accepted:
                                k_lbl = _norm_bar_key(frequency, row.get("label_at"))
                                if k_lbl in by_old_key:
                                    if by_old_key[k_lbl] == _fvals(row):
                                        counts["equal_duplicate"] += 1
                                    else:
                                        counts["quarantined"] += 1
                                else:
                                    filtered.append(row)
                            day_accepted = filtered
                        if offline_import and day_accepted:
                            kind = "daily" if frequency == "1d" else "minute"
                            prior = meta.execute("SELECT state FROM increment_coverage "
                                "WHERE day=? AND kind=? AND security=?", (day, kind, security)).fetchone()
                            digest = parent.manifest.get("free_daily_updates", {}).get(day)
                            previous_count = observed["regular_1m_by_series"].get((instrument_id, day, series), 0)
                            if (prior and prior[0] not in COMPLETE_COVERAGE and digest and
                                (kind == "daily" or previous_count + _regular_minute_count(day_accepted, day) == 240)):
                                repaired_gaps.append(dict(day=day, kind=kind, security=security,
                                                          previous_state=prior[0], collection_digest=digest))
                        for row in day_accepted:
                            accepted_rows[table].append(
                                dict(
                                    row,
                                    series_id=series,
                                    instrument_id=instrument_id,
                                    batch_id=batch_id,
                                    source_symbol=native_security(security),
                                )
                            )
                            counts["adopted"] += 1
                            adopted_days_by_table[table].add(day)

                    new_descriptors = []
                    written_objects = {}
                    for table in ("bars_1d", "bars_1m"):
                        rows = accepted_rows[table]
                        if not rows:
                            continue
                        by_series = {}
                        for r in rows:
                            by_series.setdefault(r["series_id"], []).append(r)
                        for series, s_rows in sorted(by_series.items()):
                            inst_ids = sorted({r["instrument_id"] for r in s_rows})
                            for shard_idx, start_idx in enumerate(
                                range(0, len(inst_ids), shard_securities)
                            ):
                                shard_set = set(inst_ids[start_idx : start_idx + shard_securities])
                                shard_rows = [r for r in s_rows if r["instrument_id"] in shard_set]
                                c.register("shard_rows", pd.DataFrame(shard_rows))
                                casts = ",".join(
                                    k
                                    + "::"
                                    + ("BIGINT" if k == "volume_shares" else "DECIMAL(38,12)")
                                    + " AS "
                                    + k
                                    for k in FIELDS
                                )
                                c.execute(
                                    "CREATE OR REPLACE TEMP TABLE staged AS SELECT "
                                    "series_id::INTEGER AS series_id,instrument_id::INTEGER AS instrument_id,"
                                    "trade_date::DATE AS trade_date,NULLIF(label_at,'')::TIMESTAMPTZ AS label_at,"
                                    + casts
                                    + ",preclose::VARCHAR AS preclose,batch_id::INTEGER AS batch_id,"
                                    '"source"::VARCHAR AS "source",asset_id::VARCHAR AS source_asset_id,'
                                    + ("offline_member::VARCHAR AS source_member," if offline_import is not None
                                       else "NULL::VARCHAR AS source_member,")
                                    + "source_row::BIGINT AS source_row,"
                                    "asset_id::VARCHAR AS response_id,observed_at::VARCHAR AS observed_at,"
                                    "NULL::VARCHAR AS historical_available_at,"
                                    "tradestatus::VARCHAR AS tradestatus,is_st::VARCHAR AS is_st,"
                                    "row_hash::VARCHAR AS row_hash,"
                                    + ("sha256(concat_ws('|',asset_id,offline_member,source_row::VARCHAR))"
                                       if offline_import is not None else "row_hash::VARCHAR")
                                    + " AS source_locator_hash,source_symbol::VARCHAR AS source_symbol FROM shard_rows"
                                )
                                c.unregister("shard_rows")
                                query = (
                                    "SELECT * FROM staged ORDER BY instrument_id,trade_date,label_at"
                                )
                                table_tag = ("market." + table) if writer.categorized else None
                                obj = writer.parquet(
                                    c,
                                    query,
                                    [],
                                    f"increment-{table}-{series}-{batch_id}-{shard_idx}",
                                    table=table_tag,
                                )
                                written_objects[obj["path"]] = obj["bytes"]
                                per_inst_dates = {}
                                for iid, d_str, cnt in c.execute(
                                    "SELECT instrument_id, CAST(trade_date AS VARCHAR), count(*) "
                                    "FROM staged GROUP BY instrument_id, trade_date ORDER BY instrument_id, trade_date"
                                ).fetchall():
                                    per_inst_dates.setdefault(int(iid), []).append(
                                        (str(d_str)[:10], int(cnt))
                                    )
                                for iid, day_counts in sorted(per_inst_dates.items()):
                                    dates_only = [d for d, _ in day_counts]
                                    existing_iv = parent_intervals.get(
                                        (table, int(series), int(iid)), []
                                    )
                                    for seg_start, seg_end in _segment_dates(
                                        dates_only, existing_iv
                                    ):
                                        seg_rows = sum(
                                            cnt
                                            for d, cnt in day_counts
                                            if seg_start <= d <= seg_end
                                        )
                                        new_descriptors.append(
                                            dict(
                                                obj,
                                                table=table,
                                                series_id=series,
                                                instrument_id=iid,
                                                rows=seg_rows,
                                                first_date=seg_start,
                                                last_date=seg_end,
                                                scope_start=seg_start,
                                                scope_end=seg_end,
                                                duplicate_keys=0,
                                            )
                                        )
                    combined = _merge_bar_scopes(
                        parent,
                        new_descriptors,
                        c,
                        writer,
                        written_objects=written_objects,
                        evict_days=evict_days,
                    )
                _update_daily_summary(meta, combined, {
                    (item["instrument_id"], item["series_id"])
                    for item in new_descriptors if item["table"] == "bars_1d"
                })
                meta.commit()
            finally:
                meta.close()
            published_map.update(day_digests)
            adopted_days_sorted = {k: sorted(v) for k, v in adopted_days_by_table.items()}
            manifest = dict(parent.manifest)
            manifest.pop(daily_metadata.CONTRACT, None)
            manifest.update(
                metadata=writer.object(meta_path, "sqlite3"),
                files=combined,
                input_dispositions={
                    **parent.manifest["input_dispositions"],
                    "free_update_" + batch_digest: dict(counts),
                },
                free_daily_updates=published_map,
                free_daily_contract=contract,
                free_daily_gap_summary=gaps,
                free_input_accounting_scope="normalized incremental observations; raw input dispositions retained per security/day in increment_coverage",
                free_daily_coverage={
                    **parent.manifest.get("free_daily_coverage", {}),
                    **{d: store.report(d) for d in pending_days},
                },
                bar_update=dict(
                    operation="append",
                    published_days=pending_days,
                    adopted_days_by_table=adopted_days_sorted,
                    input_rows=counts["input_rows"],
                    added_rows=counts["adopted"],
                    written_files=len(written_objects),
                    written_bytes=sum(written_objects.values()),
                ),
            )
            if offline_import is not None:
                for key in (
                    "free_daily_updates", "free_daily_contract", "free_daily_gap_summary",
                    "free_input_accounting_scope", "free_daily_coverage", "bar_update",
                ):
                    if key in parent.manifest:
                        manifest[key] = parent.manifest[key]
                    else:
                        manifest.pop(key, None)
                manifest["input_dispositions"].pop("free_update_" + batch_digest)
                manifest["input_dispositions"]["offline_" + batch_digest] = dict(counts)
                manifest["offline_bar_imports"] = {
                    **parent.manifest.get("offline_bar_imports", {}),
                    offline_import: dict(trade_dates=pending_days, added_rows=counts["adopted"],
                                         repaired_gaps=repaired_gaps),
                }
            pointer = writer.publish(
                manifest,
                expected_parent=parent.release_id,
                expected_parent_sha256=parent.sha256,
                verify_unchanged=False,
            )
            (store.root / "pending-publish.json").unlink(missing_ok=True)
            for item in writer.work.glob(f"*{batch_id}*"):
                item.unlink(missing_ok=True)
            # A separate product read probes the committed new snapshot. The publisher
            # already has its exact pointer; do not parse the whole new graph alongside the parent.
            return dict(
                parent.receipt(), release_id=pointer["release_id"], manifest_sha256=pointer["sha256"],
                unchanged=False,
                published_days=pending_days,
                adopted_days_by_table=adopted_days_sorted,
                added_rows=counts["adopted"],
                written_files=len(written_objects),
                written_bytes=sum(written_objects.values()),
                input_dispositions=dict(counts),
                gap_summary=gaps,
            )
    finally:
        store.close()
