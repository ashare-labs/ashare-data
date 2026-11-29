"""Append source observations to a MarketRelease without rebuilding its price library."""

from contextlib import closing
from datetime import date, datetime, timezone
import hashlib
import json
import re
from tempfile import NamedTemporaryFile

from ashare_data.core.model import require
from ashare_data.storage.market_release import MarketRelease, ReleaseWriter, canonical, connection, sha_file

CONTRACT = "scheduled_facts"
SCHEMA = "ad.scheduled-facts.v1"
TABLE = "reference.scheduled_facts"
KINDS = {"filing", "distribution", "security_status", "security_lifetime", "factor", "coverage"}
_COLUMNS = ("kind", "security", "key", "effective_date", "observed_at", "source",
            "asset_sha256", "record_sha256", "body")


def exact_day(value):
    day = date.fromisoformat(value)
    require(day.isoformat() == value, "SCHEDULED_FACTS_DATE", "Use YYYY-MM-DD")
    return value


def instant(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() is not None, "SCHEDULED_FACTS_TIME", "Use an offset-aware time")
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def row(kind, security, key, effective_date, observed_at, source, asset_sha256, body):
    require(kind in KINDS and all(isinstance(v, str) and v for v in (security, key, source)),
            "SCHEDULED_FACTS_ROW", "Invalid fact identity")
    require(isinstance(body, dict) and isinstance(asset_sha256, str)
            and re.fullmatch(r"[0-9a-f]{64}", asset_sha256) is not None,
            "SCHEDULED_FACTS_ROW", "A fact requires a retained source response and structured body")
    require(effective_date is not None or kind == "security_lifetime",
            "SCHEDULED_FACTS_ROW", "Missing fact date")
    if effective_date is not None:
        exact_day(effective_date)
    value = dict(kind=kind, security=security, key=key, effective_date=effective_date,
                 observed_at=instant(observed_at), source=source, asset_sha256=asset_sha256,
                 body=canonical(body).decode())
    value["record_sha256"] = hashlib.sha256(canonical(value)).hexdigest()
    return value


def layers(manifest):
    prior = manifest.get(CONTRACT)
    if prior is None:
        return []
    require(prior.get("schema") == SCHEMA and isinstance(prior.get("layers"), list),
            "SCHEDULED_FACTS_CONTRACT", "Invalid scheduled facts contract")
    return prior["layers"]


def verify_publication(writer, manifest, prior, prior_sha):
    """Check additions only. The unchanged prefix is inherited by exact descriptor."""
    old = layers(prior) if prior else []
    new = layers(manifest)
    if not old and not new:
        return
    require(new[:len(old)] == old, "SCHEDULED_FACTS_HISTORY", "Preserve prior scheduled facts")
    seen = {x["input_sha256"] for x in old}
    for entry in new[len(old):]:
        item = entry["object"]
        path = (writer.root / item["path"]).resolve()
        require(entry["input_sha256"] not in seen and entry["rows"] > 0
                and path.is_relative_to(writer.root) and path.is_file()
                and path.stat().st_size == item["bytes"] and sha_file(path) == item["sha256"],
                "SCHEDULED_FACTS_OBJECT", "Invalid immutable scheduled facts layer")
        require(prior and entry["parent_manifest_sha256"] == prior_sha,
                "SCHEDULED_FACTS_PARENT", "Scheduled facts must bind the active parent")
        seen.add(entry["input_sha256"])


def build_manifest(writer, parent, records):
    """Compose with other publication work; caller owns the formal writer lock."""
    require(writer.lock is not None and writer.root == parent.root,
            "SCHEDULED_FACTS_WRITER", "Use the common formal release writer")
    unique = {}
    for v in records:
        value = row(v["kind"], v["security"], v["key"], v["effective_date"], v["observed_at"],
                    v["source"], v["asset_sha256"], json.loads(v["body"]))
        require(v == value, "SCHEDULED_FACTS_ROW", "Fact content does not match identity")
        require(v["security"] in parent.identifiers, "SCHEDULED_FACTS_SECURITY",
                f"Security not registered in selected release: {v['security']}")
        unique[v["record_sha256"]] = v
    if not unique:
        return None
    records = [unique[k] for k in sorted(unique)]
    digest = hashlib.sha256(canonical([v["record_sha256"] for v in records])).hexdigest()
    prior = layers(parent.manifest)
    if any(entry["input_sha256"] == digest for entry in prior):
        return None
    # Explicit types avoid inference changing across shards, e.g. all-null lifetimes.
    typed_columns = "{" + ",".join(f"'{k}':'VARCHAR'" for k in _COLUMNS) + "}"
    with NamedTemporaryFile(dir=writer.work) as temp, closing(connection(threads=2)) as con:
        temp.writelines(canonical(v) + b"\n" for v in records)
        temp.flush()
        item = writer.parquet(con, "SELECT * FROM read_json(?,format='newline_delimited',columns="
                              + typed_columns + ") ORDER BY kind, security, key, observed_at, record_sha256",
                              [temp.name], f"scheduled-facts-{digest[:16]}", table=TABLE)
    entry = dict(input_sha256=digest, object=item, rows=len(records),
                 parent_manifest_sha256=parent.sha256,
                 kinds=sorted(set(v["kind"] for v in records)),
                 latest_observation=max(v["observed_at"] for v in records),
                 earliest_observation=min(v["observed_at"] for v in records))
    return dict(parent.manifest, **{CONTRACT: dict(schema=SCHEMA, layers=[*prior, entry])},
                change_set={"kind": CONTRACT, "rows": len(records), "input_sha256": digest})


def publish(root, records):
    with ReleaseWriter(root) as writer:
        parent = MarketRelease(root)
        manifest = build_manifest(writer, parent, records)
        if manifest is None:
            return dict(parent.receipt(), unchanged=True)
        result = writer.publish(manifest, expected_parent=parent.release_id,
                                expected_parent_sha256=parent.sha256, verify_unchanged=False)
        return dict(result, unchanged=False, rows=manifest["change_set"]["rows"])
