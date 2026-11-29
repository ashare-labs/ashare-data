"""Append complete index and industry observations to the formal market release."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from ashare_data.core.model import require
from ashare_data.storage.market_release import MarketRelease, ReleaseWriter, canonical

CONTRACT = "membership_snapshots"
TZ = ZoneInfo("Asia/Shanghai")


def timestamp(value):
    result = datetime.fromisoformat(value)
    require(result.utcoffset() is not None, "MEMBERSHIP_TIME", "Timestamp must include an offset")
    return result.astimezone(TZ)


def day(value):
    require(isinstance(value, str) and date.fromisoformat(value).isoformat() == value,
            "MEMBERSHIP_DATE", "Use an ISO date")
    return value


def member_security(code):
    """The stored market uses BJ.######; also read pre-fix snapshots without rewriting them."""
    if isinstance(code, str) and re.fullmatch(r"[0-9]{6}\.(?:XBSE|XBEI|BJ)", code):
        return "BJ." + code[:6]
    require(isinstance(code, str) and re.fullmatch(r"(?:[0-9]{6}\.(?:XSHG|XSHE)|BJ\.[0-9]{6})", code),
            "MEMBERSHIP_ROWS", "Invalid member identity")
    return code


def member_rows(rows):
    return sorted(({**m, "security": member_security(m["security"])} for m in rows),
                  key=lambda m: m["security"])


def validate(event):
    require(event["kind"] in {"csi_index", "sw_industry"}, "MEMBERSHIP_KIND", "Unknown dataset")
    pattern = r"[0-9]{6}" if event["kind"] == "csi_index" else r"[0-9]{6}\.SI"
    require(re.fullmatch(pattern, event["group"]), "MEMBERSHIP_GROUP", "Invalid group code")
    observed = timestamp(event["observed_at"])
    require(observed <= datetime.now(TZ), "MEMBERSHIP_TIME", "Observation cannot be in the future")
    require(event["status"] in {"received", "failed"}, "MEMBERSHIP_STATUS", "Unknown status")
    members = event["members"]
    require(isinstance(members, list), "MEMBERSHIP_ROWS", "Expected member list")
    if event["status"] == "failed":
        require(not members and event.get("error") and not event.get("historical"),
                "MEMBERSHIP_ROWS", "Failed capture must have no members and an error")
    else:
        require(bool(members) and len(members) == event["expected_count"],
                "MEMBERSHIP_ROWS", "Incomplete snapshot")
        codes = [member_security(m["security"]) for m in members]
        require(len(set(codes)) == len(codes),
                "MEMBERSHIP_ROWS", "Invalid or duplicate member identity")
        for row in members:
            require(row.get("name"), "MEMBERSHIP_ROWS", "Missing member name")
    if event.get("historical"):
        available = timestamp(event["available_at"])
        require(event["status"] == "received" and available <= observed
                and day(event["effective_from"]) <= day(event["effective_through"]) <= observed.date().isoformat(),
                "MEMBERSHIP_BACKFILL", "Invalid historical effective/available dates")
        evidence = event["evidence"]
        require(evidence["authority"] and evidence["document_id"]
                and evidence["archive_url"].startswith("https://")
                and re.fullmatch(r"[0-9a-f]{64}", evidence["artifact_sha256"]),
                "MEMBERSHIP_BACKFILL", "Supply verified dated archive, authority and artifact")
    else:
        require(event["available_at"] == event["observed_at"]
                and event.get("effective_from") is None and event.get("effective_through") is None,
                "MEMBERSHIP_TIME", "A current snapshot cannot backdate availability or effective time")
        require(event.get("receipts") or event["status"] == "failed", "MEMBERSHIP_SOURCE",
                "A current success needs source receipts")
    return event


def descriptor(item, event):
    result = {name: event[name] for name in ("kind", "group", "status", "available_at", "observed_at",
                                            "effective_from", "effective_through", "historical")}
    return {**item, **result, "observed_day": timestamp(event["observed_at"]).date().isoformat()}


def object_bytes(root, item):
    path = (root / item["path"]).resolve()
    require(path.is_relative_to(root), "MEMBERSHIP_OBJECT", "Object escaped the release")
    body = path.read_bytes()
    require(len(body) == item["bytes"] and hashlib.sha256(body).hexdigest() == item["sha256"],
            "MEMBERSHIP_OBJECT", "Membership object differs from the release")
    return body


def load_event(release, item):
    event = validate(json.loads(object_bytes(release.root, item)))
    expected = descriptor({key: item[key] for key in ("path", "sha256", "bytes")}, event)
    if event.get("historical"):
        source = item["artifact"]
        require(source["sha256"] == event["evidence"]["artifact_sha256"],
                "MEMBERSHIP_BACKFILL", "Archive artifact differs")
        expected["artifact"] = source
    require(item == expected, "MEMBERSHIP_OBJECT", "Membership descriptor differs from the object")
    return event


def verify_historical(event, raw):
    value = json.loads(raw)
    fields = ("kind", "group", "effective_from", "effective_through", "expected_count")
    require(value["schema"] == "ad.reviewed_historical_membership.v1"
            and all(event[key] == value[key] for key in fields)
            and member_rows(event["members"]) == member_rows(value["members"])
            and value["published_at"] == event["available_at"]
            and event["evidence"] == {
                **value["evidence"], "artifact_sha256": hashlib.sha256(raw).hexdigest()
            },
            "MEMBERSHIP_BACKFILL", "Reviewed archive contents differ from staged snapshot")


def guard(writer, manifest, prior):
    """Check newly appended assets only; preserve exact previously pinned descriptors."""
    before = (prior or {}).get(CONTRACT, [])
    next_items = manifest.get(CONTRACT, [])
    require(isinstance(next_items, list) and next_items[:len(before)] == before,
            "MEMBERSHIP_HISTORY", "Preserve all prior classification snapshots")
    if len(next_items) == len(before):
        return
    known = {row["sha256"] for row in before}
    for item in next_items[len(before):]:
        require(item["sha256"] not in known, "MEMBERSHIP_HISTORY", "Duplicate snapshot")
        event = load_event(writer, item)
        if event.get("historical"):
            verify_historical(event, object_bytes(writer.root, item["artifact"]))
        known.add(item["sha256"])


def publish(root, paths, *, defer_if_unavailable=False):
    """Commit locally staged observations; no source requested and no price data rewritten."""
    if not (Path(root) / "CURRENT.json").is_file():
        if defer_if_unavailable:
            return {"deferred": True, "reason": "release_root_unmounted_or_absent"}
        raise FileNotFoundError(f"No formal release CURRENT.json at {root}")
    with ExitStack() as stack:
        try:
            writer = stack.enter_context(ReleaseWriter(root))
        except BlockingIOError:
            if not defer_if_unavailable:
                raise
            return {"deferred": True, "reason": "writer_busy"}
        parent = MarketRelease(root)
        existing = parent.manifest.get(CONTRACT, [])
        known = {row["sha256"] for row in existing}
        known_archives = {row["artifact"]["sha256"] for row in existing if row["historical"]}
        added = []
        for path in paths:
            path = Path(path)
            if path.stem in known:
                continue
            event = validate(json.loads(path.read_bytes()))
            body = canonical(event)
            sha = hashlib.sha256(body).hexdigest()
            if sha in known or (event["historical"] and (
                event["evidence"]["artifact_sha256"] in known_archives
            )):
                continue
            if event["status"] == "received" and not event["historical"]:
                from ashare_data.providers.free_updates.membership_history import verify_current
                verify_current(event, path.parent.parent / "raw")
            temp = writer.work / (uuid4().hex + ".membership.partial")
            try:
                temp.write_bytes(body)
                item = descriptor(writer.object(temp, "json", table="reference.membership"), event)
                if event.get("historical"):
                    raw = path.with_suffix(".archive").read_bytes()
                    require(hashlib.sha256(raw).hexdigest() == event["evidence"]["artifact_sha256"],
                            "MEMBERSHIP_BACKFILL", "Historical archive artifact missing or different")
                    temp.write_bytes(raw)
                    verify_historical(event, raw)
                    item["artifact"] = writer.object(temp, "archive", table="reference.membership")
                    known_archives.add(item["artifact"]["sha256"])
            finally:
                temp.unlink(missing_ok=True)
            added.append(item)
            known.add(sha)
        if not added:
            return {"release_id": parent.release_id, "published": 0, "manifest_sha256": parent.sha256}
        manifest = {**parent.manifest, CONTRACT: [*existing, *added]}
        receipt = writer.publish(manifest, expected_parent=parent.release_id,
                                 expected_parent_sha256=parent.sha256, verify_unchanged=False)
        return {**receipt, "manifest_sha256": receipt["sha256"], "published": len(added)}
