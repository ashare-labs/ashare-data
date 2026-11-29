"""Slice the frozen reference graph for an Air development MarketRelease."""
from collections import defaultdict
from contextlib import closing, contextmanager
import sqlite3

from ashare_data.core.model import require
from ashare_data.financials.tables import ENDPOINTS, TABLES, VERSION
from ashare_data.storage.financial_release import table_set_hash
from ashare_data.storage.market_release import connection


@contextmanager
def metadata_source(release):
    """Project Mini's known additive overlay without copying its base database or changing a pooled connection."""
    delta = release.manifest.get("daily_metadata_delta")
    if not delta:
        with release.metadata() as db:
            yield db
        return
    require(delta.get("schema") == "ad.daily-metadata-delta.v1", "SAMPLE_DELTA_PARENT",
            "Unknown metadata delta format")
    with closing(sqlite3.connect(release.verify(release.manifest["metadata"]).as_uri() +
                                 "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS additions",
                   (release.verify(delta["object"]).as_uri() + "?mode=ro&immutable=1",))
        # release_daily_summary (the only replace-by-key overlay) is rebuilt from the exported price rows.
        for name in ("source_assets", "source_aliases", "data_batches", "batch_inputs"):
            require(list(db.execute(f"SELECT name FROM pragma_table_info('{name}','main')")) ==
                    list(db.execute(f"SELECT name FROM pragma_table_info('{name}','additions')")),
                    "SAMPLE_DELTA_PARENT", f"Incompatible overlay table: {name}")
            db.execute(f"CREATE TEMP VIEW {name} AS SELECT * FROM main.{name} UNION ALL "
                       f"SELECT * FROM additions.{name}")
        yield db


CMES = {"reference.cmes_company", "reference.cmes_daily_metrics", "source.cmes_financial_reports",
        "source.cmes_action_records", "source.cmes_records"}


def financial_sample(release, writer, securities, issuers, start, end):
    """Retain selected issuers' versions and their evidence; never pass through full-market Parquets."""
    groups = defaultdict(list)
    for f in release.manifest.get("evidence", []):
        key = f.get("table")
        if (f.get("kind") == "financial_table" and key in TABLES or f.get("kind") == "cmes_table" and
                key in CMES):
            groups[key].append(str(release.verify(f)))
    if not groups:
        return [], None, set(), set()

    with closing(connection(threads=2)) as db:
        ordered = [
            "financial.report_versions", "financial.disclosure_events", "financial.observations",
            "financial.extractions", "financial.visibility", "corporate_action.events",
            "reference.exchange_calendar", "reference.price_limits", "reference.share_observations",
            "reference.factor_observations", "reference.security_status",
            "meta.financial_coverage", "financial.links", "meta.financial_captures",
            "quality.financial_quarantine", "reference.cmes_company", "reference.cmes_daily_metrics",
            "source.cmes_financial_reports", "source.cmes_action_records", "source.cmes_records",
        ]
        db.execute("CREATE TEMP TABLE endpoint(kind VARCHAR,id VARCHAR)")
        db.execute("CREATE TEMP TABLE coverage_tasks(batch_key VARCHAR,task_id VARCHAR)")
        batches, assets, result = set(), set(), []
        for table in ordered:
            if not groups[table]:
                continue
            params = [groups[table]]
            inputs = "read_parquet(?,union_by_name=true)"
            if table in ("financial.report_versions", "financial.disclosure_events", "financial.observations"):
                predicate = "issuer_id=ANY(?)"
                params.append(issuers)
            elif table in ("financial.extractions", "source.cmes_financial_reports"):
                predicate = "report_version_id IN (SELECT id FROM endpoint WHERE kind='report')"
            elif table == "source.cmes_action_records":
                predicate = "event_id IN (SELECT id FROM endpoint WHERE kind='action')"
            elif table == "source.cmes_records":
                if not db.execute("SELECT 1 FROM endpoint WHERE kind='native_record' LIMIT 1").fetchone():
                    continue
                predicate = "record_id IN (SELECT id FROM endpoint WHERE kind='native_record')"
            elif table == "financial.visibility":
                predicate = "observation_id IN (SELECT id FROM endpoint WHERE kind='observation')"
            elif table == "financial.links":
                # Only relationships of selected nodes, plus their reference to captured evidence.
                predicate = ("(from_type,from_id) IN (SELECT kind,id FROM endpoint) AND "
                             "(to_type='capture' OR (to_type,to_id) IN (SELECT kind,id FROM endpoint))")
            elif table == "meta.financial_captures":
                predicate = ("capture_id IN (SELECT id FROM endpoint WHERE kind='needed_capture') OR "
                             "(batch_key,task_id) IN (SELECT * FROM coverage_tasks)")
            elif table == "quality.financial_quarantine":
                predicate = "capture_id IN (SELECT id FROM endpoint WHERE kind='capture')"
            elif table == "reference.exchange_calendar":
                predicate = "date BETWEEN ? AND ?"
                params.extend((start, end))
            else:
                predicate = "security=ANY(?)"
                params.append(securities)
                if table in ("reference.price_limits", "reference.security_status", "reference.cmes_daily_metrics",
                             "reference.factor_observations"):
                    predicate += " AND trade_date BETWEEN ? AND ?"
                    params.extend((start, end))
            # Materialize only the tiny projection once. The serializer reconciles local values.
            db.execute(f"CREATE OR REPLACE TEMP TABLE selected AS SELECT DISTINCT * FROM {inputs} WHERE "
                       + predicate, params)
            count = db.execute("SELECT count(*) FROM selected").fetchone()[0]
            if table in CMES - {"source.cmes_records"}:
                db.execute("INSERT INTO endpoint SELECT DISTINCT 'native_record',record_id FROM selected")
            if table == "source.cmes_records":
                assets.update(v[0] for v in db.execute(
                    "SELECT DISTINCT source_asset_id FROM selected WHERE source_asset_id IS NOT NULL").fetchall())
            if table == "meta.financial_coverage":
                db.execute("INSERT INTO coverage_tasks SELECT DISTINCT batch_key,task_id FROM selected")
                batches.update(r[0] for r in db.execute("SELECT DISTINCT batch_key FROM selected").fetchall())
            if table == "financial.links":
                db.execute("INSERT INTO endpoint SELECT DISTINCT 'needed_capture',to_id FROM selected "
                           "WHERE to_type='capture'")
            for kind, (name, col) in ENDPOINTS.items():
                if name == table:
                    db.execute(f"INSERT INTO endpoint SELECT ?,{col} FROM selected", [kind])
            if table == "meta.financial_captures":
                for raw, normalized in db.execute("SELECT DISTINCT raw_asset_id,normalized_asset_id FROM selected").fetchall():
                    assets.update(v for v in (raw, normalized) if v)
            # Preserve an explicit empty action table only if the source actually published that table.
            # ReleasedCorporateView uses its presence to distinguish no event from no data source.
            if not count and table != "corporate_action.events":
                continue
            obj = writer.parquet(db, "SELECT * FROM selected", [], "sample-" + table)
            result.append(dict(obj, kind="financial_table" if table in TABLES else "cmes_table",
                               partition_key="sample", rows=count, table=table))
        contract = None
        if release.manifest.get("financial_reference_tables"):
            contract = dict(schema=VERSION, table_names=list(TABLES), candidate_ids=[],
                            table_set_sha256=table_set_hash(result), full_history_complete=False)
        return result, contract, batches, assets
