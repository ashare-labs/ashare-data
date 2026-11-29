"""Point-in-time membership reads pinned to a formal market release."""


from ashare_data.core.model import require
from ashare_data.storage.market_release import MarketRelease
from ashare_data.storage.membership_release import CONTRACT, day, load_event, member_rows, member_security, timestamp


class ReleasedMembership:
    def __init__(self, root, release_id=None, *, manifest_sha256=None):
        self.release = MarketRelease(root, release_id, expected_manifest_sha256=manifest_sha256)

    @classmethod
    def from_release(cls, release):
        require(isinstance(release, MarketRelease), "MEMBERSHIP_RELEASE", "Use a pinned MarketRelease")
        reader = cls.__new__(cls)
        reader.release = release
        return reader

    def snapshot(self, kind, group, *, date, as_of):
        """Require same-day evidence or a verified archived interval, with no forward-fill."""
        date, cutoff = day(date), timestamp(as_of)
        require(date <= cutoff.date().isoformat(), "MEMBERSHIP_TIME", "Target day is after the cutoff")
        visible = [
            row for row in self.release.manifest.get(CONTRACT, [])
            if row["kind"] == kind and row["group"] == group
            and (row["effective_from"] <= date <= row["effective_through"] if row["historical"]
                 else row["observed_day"] == date)
            and timestamp(row["available_at"]) <= cutoff
        ]
        binding = {"release_id": self.release.release_id, "manifest_sha256": self.release.sha256}
        if not visible:
            return {"kind": kind, "group": group, "date": date, "status": "missing",
                    "members": [], **binding}
        # A failed attempt is never interpreted as a carry-forward. A reviewed archive
        # can fill a failed day when the archived document itself was visible by as_of.
        captures = [row for row in visible if not row["historical"]]
        last = max(captures, key=lambda row: (row["status"] == "received", timestamp(row["available_at"])), default=None)
        archives = [row for row in visible if row["historical"]]
        if (last is None or last["status"] == "failed") and archives:
            latest = max(timestamp(row["available_at"]) for row in archives)
            alternatives = [load_event(self.release, row) for row in archives
                            if timestamp(row["available_at"]) == latest]
            if len({tuple(sorted(member_security(m["security"]) for m in event["members"]))
                    for event in alternatives}) != 1:
                return {"kind": kind, "group": group, "date": date, "status": "conflicting_archives",
                        "members": [], **binding}
            last = max((row for row in archives if timestamp(row["available_at"]) == latest),
                       key=lambda row: timestamp(row["observed_at"]))
        event = load_event(self.release, last)
        return {**event, "members": member_rows(event["members"]), "date": date,
                "snapshot_sha256": last["sha256"], **binding}

    def coverage(self, kind, group, *, days, end_of_day="23:59:59.999999+08:00"):
        """Return explicit day coverage, with the caller's official trading session list."""
        results = [self.snapshot(kind, group, date=d, as_of=d + "T" + end_of_day)
                   for d in sorted(set(days))]
        return [dict(date=row["date"], status=row["status"], members=len(row["members"]))
                for row in results]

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
            "gaps": {row["group"]: row["status"] for row in reports if row["status"] != "received"},
        }
