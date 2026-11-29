"""Point-in-time membership reads pinned to a formal market release."""

from datetime import date as Date

from ashare_data.core.model import require
from ashare_data.storage.market_release import MarketRelease
from ashare_data.storage.membership_release import CONTRACT, day, load_event, member_rows, member_security, timestamp

MAX_CARRY_DAYS = 7


class ReleasedMembership:
    def __init__(self, root, release_id=None, *, manifest_sha256=None):
        self.release = MarketRelease(root, release_id, expected_manifest_sha256=manifest_sha256)

    @classmethod
    def from_release(cls, release):
        require(isinstance(release, MarketRelease), "MEMBERSHIP_RELEASE", "Use a pinned MarketRelease")
        reader = cls.__new__(cls)
        reader.release = release
        return reader

    def snapshot(self, kind, group, *, date, as_of, exact=False):
        """Prefer exact evidence, otherwise visibly carry an unexpired live observation."""
        date, cutoff = day(date), timestamp(as_of)
        require(date <= cutoff.date().isoformat(), "MEMBERSHIP_TIME", "Target day is after the cutoff")
        visible = [
            row for row in self.release.manifest.get(CONTRACT, [])
            if row["kind"] == kind and row["group"] == group and timestamp(row["available_at"]) <= cutoff
        ]
        base = {"kind": kind, "group": group, "date": date, "release_id": self.release.release_id,
                "manifest_sha256": self.release.sha256}
        captures = [row for row in visible if not row["historical"] and row["observed_day"] == date]
        last = max(captures, key=lambda row: (row["status"] == "received", timestamp(row["available_at"])), default=None)
        archives = [row for row in visible if row["historical"]]
        covering = [row for row in archives if row["effective_from"] <= date <= row["effective_through"]]
        if (last is None or last["status"] == "failed") and covering:
            latest = max(timestamp(row["available_at"]) for row in covering)
            alternatives = [load_event(self.release, row) for row in covering
                            if timestamp(row["available_at"]) == latest]
            if len({tuple(sorted(member_security(m["security"]) for m in event["members"]))
                    for event in alternatives}) != 1:
                return {**base, "status": "conflicting_archives", "members": [], "stale": False,
                        "exact_day_status": "conflicting_archives", "snapshot_date": None, "age_days": None}
            last = max((row for row in covering if timestamp(row["available_at"]) == latest),
                       key=lambda row: timestamp(row["observed_at"]))
        exact_status = last["status"] if last is not None else "missing"
        age, blocked = None, None
        snapshot_date = date if exact_status == "received" else None
        if exact_status != "received" and not exact:
            prior = max((row for row in visible if not row["historical"] and
                         row["status"] == "received" and row["observed_day"] < date),
                        key=lambda row: timestamp(row["available_at"]), default=None)
            if prior is not None:
                origin = prior["observed_day"]
                gap = (Date.fromisoformat(date) - Date.fromisoformat(origin)).days
                if gap > MAX_CARRY_DAYS:
                    blocked = "expired"
                elif any(origin < row["effective_from"] <= date or
                         origin <= row["effective_through"] < date for row in archives):
                    blocked = "reviewed_boundary"
                else:
                    last, snapshot_date, age = prior, origin, gap
        metadata = {"stale": age is not None, "exact_day_status": exact_status,
                    "snapshot_date": snapshot_date, "age_days": age if age is not None else (0 if snapshot_date else None)}
        if blocked:
            metadata["carry_blocked"] = blocked
        if last is None:
            return {**base, **metadata, "status": "missing", "members": []}
        event = load_event(self.release, last)
        return {**event, **base, **metadata, "members": member_rows(event["members"]),
                "snapshot_sha256": last["sha256"]}

    def coverage(self, kind, group, *, days, end_of_day="23:59:59.999999+08:00"):
        """Return explicit day coverage, with the caller's official trading session list."""
        results = [self.snapshot(kind, group, date=d, as_of=d + "T" + end_of_day)
                   for d in sorted(set(days))]
        return [dict(date=row["date"], status=row["exact_day_status"],
                     members=len(row["members"]) if not row["stale"] else 0,
                     usable_members=len(row["members"]),
                     **{key: row[key] for key in ("stale", "snapshot_date", "age_days", "carry_blocked")
                        if key in row}) for row in results]

    def industries(self, security, *, date, as_of, groups):
        """Reverse point-in-time industry lookup over an explicit universe of groups."""
        security = member_security(security)
        reports = [self.snapshot("sw_industry", group, date=date, as_of=as_of)
                   for group in sorted(set(groups))]
        return {
            "security": security,
            "date": date,
            "industries": [row["group"] for row in reports
                           if any(i["security"] == security for i in row["members"])],
            "gaps": {row["group"]: row["exact_day_status"] for row in reports
                     if row["exact_day_status"] != "received"},
            "stale": {row["group"]: row["snapshot_date"] for row in reports if row["stale"]},
        }
