"""Collect complete day snapshots using existing reviewed public membership endpoints."""

from datetime import datetime
import gzip
import hashlib
import json
from pathlib import Path
import re

from ashare_data.core.model import DataError
from ashare_data.providers.free_updates.free_update_current_members import sw_members
from ashare_data.providers.free_updates.free_update_industry_directory import URL, parse
from ashare_data.providers.free_updates.free_update_reference import collect_index_components
from ashare_data.providers.free_updates.free_update_worker import Capture
from ashare_data.storage.market_release import atomic_write, canonical
from ashare_data.storage.membership_release import TZ, day, member_rows, member_security, timestamp, validate

BENCHMARKS = {"000300": 300, "000905": 500}
SW_MARKETS = {"SH": "XSHG", "SZ": "XSHE", "BJ": "XBSE"}
CSI_MARKETS = {"上海证券交易所": "XSHG", "深圳证券交易所": "XSHE", "北京证券交易所": "XBSE"}
LEVEL_NAMES = {1: "sw_index_first_info", 2: "sw_index_second_info", 3: "sw_index_third_info"}


def _write(path, event, *, artifact=None):
    root = Path(path)
    root.mkdir(parents=True, exist_ok=True)
    body = canonical(validate(event))
    path = root / (hashlib.sha256(body).hexdigest() + ".json")
    if artifact is not None:
        atomic_write(path.with_suffix(".archive"), artifact)
    atomic_write(path, body)
    return path


def _csi(capture, code, expected):
    source = collect_index_components(capture, {"symbol": code})
    labels = {str(r["日期"])[:10] for r in source}
    if len(labels) != 1:
        raise ValueError("CSI current workbook has multiple date labels")
    label = day(labels.pop())
    return [
        {"security": member_security(r["成分券代码"] + "." + CSI_MARKETS[r["交易所"]]), "name": r["成分券名称"]}
        for r in source
    ], expected, {"source_date_label": label, "kind": "official current workbook"}


def _industry(capture, group, level, directory):
    rows = sw_members(capture, {"symbol": group}, level=level)
    members = []
    for row in rows:
        symbol, exchange = row["股票代码"].split(".")
        members.append({"security": member_security(symbol + "." + SW_MARKETS[exchange]), "name": row["股票简称"]})
    return members, directory["成份个数"], {
        "source_date_label": capture.dataset_metadata.get("source_page_date"),
        "industry_name": directory["行业名称"], "level": level,
        "parent_industry_name": directory.get("上级行业"),
    }


def _capture(root, capture, kind, group, load, *, shared_receipts=()):
    before = len(capture.receipts)
    event = {
        "kind": kind, "group": group, "members": [], "historical": False, "status": "failed",
        "effective_from": None, "effective_through": None,
    }
    try:
        rows, expected, source = load()
        event.update(status="received", members=sorted(rows, key=lambda m: m["security"]),
                     expected_count=expected, source=source)
    except (DataError, ValueError, KeyError, OSError, RuntimeError) as exc:
        event["error"] = str(exc) or type(exc).__name__
    finally:
        event["available_at"] = event["observed_at"] = datetime.now(TZ).isoformat()
        event["receipts"] = [*shared_receipts, *capture.receipts[before:]]
    try:
        if event["status"] == "received" and event["kind"] == "csi_index":
            if event["source"]["source_date_label"] > timestamp(event["observed_at"]).date().isoformat():
                raise DataError("MEMBERSHIP_TIME", "Current CSI workbook label is in the future")
        return _write(root, event), event
    except DataError as exc:
        if event["status"] == "failed":
            raise
        event.update(status="failed", members=[], error=str(exc))
        return _write(root, event), event


def collect(staging, *, benchmarks=None, industry_levels=(1,), industry_groups=None,
            skip_industry=(), capture=None):
    """Retain successes and known failures. No call can publish formal data directly.

    industry_groups optionally fixes the expected universe so directory failures
    and disappearing groups can be recorded for those exact scopes.
    """
    staging = Path(staging)
    stage = staging / "snapshots"
    capture = capture or Capture(staging / "raw", request_limit=600)
    indices = dict(BENCHMARKS if benchmarks is None else benchmarks)
    levels = sorted(set(industry_levels))
    if not set(levels) <= LEVEL_NAMES.keys():
        raise ValueError("SW industry levels must be 1, 2 or 3")
    if any(not re.fullmatch(r"\d{6}", code) or type(n) is not int or n < 1
           or (code in BENCHMARKS and n != BENCHMARKS[code])
           for code, n in indices.items()):
        raise ValueError("CSI codes and positive expected counts are required")
    groups = None if industry_groups is None else dict(industry_groups)
    if groups is not None and (not set(groups.values()) <= set(levels)
                               or any(not re.fullmatch(r"\d{6}\.SI", g) for g in groups)):
        raise ValueError("SW group codes and configured industry levels are required")
    captured, discovery_errors = [], {}

    for code, expected in sorted(indices.items()):
        captured.append(_capture(stage, capture, "csi_index", code,
                                 lambda: _csi(capture, code, expected)))

    directory = {}
    before = len(capture.receipts)
    if levels:
        try:
            body = capture.get(URL)
            for level in levels:
                rows, _ = parse(body, LEVEL_NAMES[level])
                directory.update({r["行业代码"]: (level, r) for r in rows})
        except (DataError, ValueError, KeyError, OSError, RuntimeError) as exc:
            discovery_errors["sw_directory"] = str(exc) or type(exc).__name__
    shared = capture.receipts[before:]
    selected = groups if groups is not None else {group: level for group, (level, _) in directory.items()}
    discovered = staging / "industry-groups.json"
    if groups is None and discovered.exists():
        previous = json.loads(discovered.read_bytes())
        if previous["levels"] == levels:
            selected = {**previous["groups"], **selected}
    if groups is None and levels and not discovery_errors:
        atomic_write(discovered, canonical({"levels": levels, "groups": selected}))
    for group, level in sorted(selected.items()):
        if group in skip_industry:
            continue

        def load():
            if discovery_errors:
                raise ValueError(discovery_errors["sw_directory"])
            if group not in directory or directory[group][0] != level:
                raise ValueError("industry absent from the current selected-level directory")
            return _industry(capture, group, level, directory[group][1])

        captured.append(_capture(stage, capture, "sw_industry", group, load, shared_receipts=shared))

    return {"captures": [{"path": str(path), "kind": event["kind"], "group": event["group"],
                          "status": event["status"], "members": len(event["members"]),
                          "observed_day": timestamp(event["observed_at"]).date().isoformat(),
                          "error": event.get("error")} for path, event in captured],
            "discovery_errors": discovery_errors}


def verify_current(event, capture_root):
    """Replay exact independently identified source bytes before formal publication."""
    receipts = list(event["receipts"])

    class Replay:
        def __init__(self):
            self.index = 0
            self.dataset_metadata = {}

        def get(self, expected_url):
            if self.index >= len(receipts):
                raise ValueError("missing membership source receipt")
            receipt = receipts[self.index]
            self.index += 1
            sha = receipt["sha256"]
            if receipt["url"] != expected_url or receipt["status"] != 200 or not re.fullmatch(
                r"[0-9a-f]{64}", sha
            ):
                raise ValueError("membership source receipt does not match request")
            if timestamp(receipt["received_at"]) > timestamp(event["observed_at"]):
                raise ValueError("membership observation predates receipt")
            with gzip.open(Path(capture_root) / (sha + ".gz"), "rb") as stream:
                raw = stream.read(receipt["bytes"] + 1)
            if len(raw) != receipt["bytes"] or hashlib.sha256(raw).hexdigest() != sha:
                raise ValueError("membership source bytes differ from receipt")
            return raw

    replay = Replay()
    if event["kind"] == "csi_index" and event["source"]["source_date_label"] > timestamp(
        event["observed_at"]
    ).date().isoformat():
        raise ValueError("current workbook label is in the future")
    group = event["group"]
    if event["kind"] == "csi_index":
        rows, expected, meta = _csi(replay, group, BENCHMARKS.get(group, event["expected_count"]))
    else:
        level = event["source"]["level"]
        groups, _ = parse(replay.get(URL), LEVEL_NAMES[level])
        directory = next((row for row in groups if row["行业代码"] == group), None)
        if not directory:
            raise ValueError("membership group absent from reviewed directory")
        rows, expected, meta = _industry(replay, group, level, directory)
    if replay.index != len(receipts) or expected != event["expected_count"] or meta != event["source"] or (
        member_rows(rows) != member_rows(event["members"])
    ):
        raise ValueError("staged membership differs from the captured source")


def stage_historical(staging, archive):
    """Import an operator-reviewed dated archive, not a renamed current response.

    The document identity, archived bytes, original availability and explicit
    coverage are retained. An ordinary current collector never calls this.
    """
    artifact = Path(archive).read_bytes()
    value = json.loads(artifact)
    if value.get("schema") != "ad.reviewed_historical_membership.v1":
        raise ValueError("expected a reviewed historical membership archive")
    evidence = value["evidence"]
    if "/autofile/cons/" in evidence["archive_url"] or "legulegu.com/stockdata/" in evidence["archive_url"]:
        raise ValueError("current-only source cannot establish historical membership")
    event = {
        "kind": value["kind"], "group": value["group"], "members": member_rows(value["members"]),
        "historical": True, "status": "received", "available_at": value["published_at"],
        "effective_from": value["effective_from"], "effective_through": value["effective_through"],
        "observed_at": datetime.now(TZ).isoformat(), "expected_count": value["expected_count"],
        "evidence": {**evidence, "artifact_sha256": hashlib.sha256(artifact).hexdigest()},
    }
    # Separate copies of the same dated archive should not create revisions.
    existing = Path(staging) / "snapshots"
    if existing.exists():
        for path in existing.glob("*.archive"):
            if path.read_bytes() == artifact and path.with_suffix(".json").exists():
                return path.with_suffix(".json")
    return _write(existing, event, artifact=artifact)
