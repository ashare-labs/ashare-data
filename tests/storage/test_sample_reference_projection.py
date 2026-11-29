"""CMES v2 stores native statement values on raw record IDs, separately from report context."""
from contextlib import closing
from types import SimpleNamespace

from ashare_data.storage.financial_release import table_set_hash
from ashare_data.storage.market_release import ReleaseWriter, connection
from ashare_data.storage.sample_references import financial_sample


def test_cmes_statement_retains_linked_source_amount_and_not_another_issuer(tmp_path):
    with ReleaseWriter(tmp_path / "objects", free_reserve_bytes=0) as writer, closing(connection()) as c:
        evidence = []
        for table, sql in {
            "financial.report_versions": "SELECT * FROM (VALUES ('r1','issuer1'),('r2','issuer2')) "
                                         "t(report_version_id,issuer_id)",
            "source.cmes_financial_reports": "SELECT * FROM (VALUES ('r1','raw1'), ('r2','raw2')) "
                                             "t(report_version_id,record_id)",
            "source.cmes_records": """SELECT * FROM (VALUES
                ('raw1','a1','["净利润"]','["123.45"]'),('raw2','a2','["净利润"]','["999.99"]'))
                t(record_id,source_asset_id,headers_json,values_json)""",
        }.items():
            obj = writer.parquet(c, sql, [], "input-" + table)
            evidence.append(dict(obj, table=table, kind="cmes_table" if table.startswith("source.")
                                 else "financial_table"))
        source = SimpleNamespace(manifest={"evidence": evidence, "financial_reference_tables": {"schema": "ok"}},
                                 verify=lambda item: writer.root / item["path"])
        items, contract, _, assets = financial_sample(source, writer, ["600900.XSHG"], ["issuer1"],
                                                       "2024-01-01", "2024-01-31")
        assert contract["table_set_sha256"] == table_set_hash(items)
        assert assets == {"a1"}
        paths = {i["table"]: str(writer.root / i["path"]) for i in items}
        assert c.execute("""SELECT r.issuer_id,v.headers_json,v.values_json
                FROM read_parquet(?) r JOIN read_parquet(?) USING(report_version_id)
                JOIN read_parquet(?) v USING(record_id)""",
                         [paths["financial.report_versions"], paths["source.cmes_financial_reports"],
                          paths["source.cmes_records"]]).fetchall() == [("issuer1", '["净利润"]', '["123.45"]')]
