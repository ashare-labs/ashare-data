"""Read newly collected source facts from a fixed formal release and aware cutoff."""

from contextlib import closing
from decimal import Decimal
import json

from ashare_data.core.model import require
from ashare_data.storage.market_release import MarketRelease, connection
from ashare_data.storage.scheduled_facts import KINDS, exact_day, instant, layers


class ScheduledFacts:
    def __init__(self, release):
        require(isinstance(release, MarketRelease), "SCHEDULED_FACTS_RELEASE", "Use one frozen MarketRelease")
        self.release = release
        self._layers = layers(release.manifest)

    def _query(self, kind, security, cutoff, *, key=None, date=None, start=None, end=None, source=None, latest_by_security=False):
        securities = [security] if isinstance(security, str) else list(security)
        require(kind in KINDS and all(x in self.release.identifiers for x in securities),
                "SCHEDULED_FACTS_QUERY", "Use supported fact type and known frozen securities")
        if not securities:
            return []
        cutoff = instant(cutoff)
        date = exact_day(date) if date is not None else None
        start = exact_day(start) if start is not None else None
        end = exact_day(end) if end is not None else None
        require(start is None or end is None or start <= end,
                "SCHEDULED_FACTS_QUERY", "Start cannot be after end")
        paths = [str(self.release.verify(v["object"])) for v in self._layers
                 if kind in v["kinds"] and v["earliest_observation"] <= cutoff]
        if not paths:
            return []
        filters = [("kind=?", kind), ("security=ANY(?)", securities), ("observed_at<=?", cutoff)]
        for clause, value in (("key=?", key), ("effective_date=?", date), ("effective_date>=?", start),
                              ("effective_date<=?", end), ("source=?", source)):
            if value is not None:
                filters.append((clause, value))
        with closing(connection(threads=2)) as db:
            # Distinct for replayed observations which may occur in a larger reclaimed input.
            sql = ("SELECT DISTINCT * FROM read_parquet(?) WHERE " +
                   " AND ".join(clause for clause, _ in filters) +
                   (" QUALIFY observed_at = max(observed_at) OVER (PARTITION BY security)"
                    if latest_by_security else "") + " ORDER BY observed_at DESC, record_sha256")
            query = db.execute(sql, [paths, *(value for _, value in filters)])
            names = [v[0] for v in query.description]
            results = [dict(zip(names, values, strict=True)) for values in query.fetchall()]
        for result in results:
            result["body"] = json.loads(result["body"])
        return results

    @staticmethod
    def _latest(observed):
        if not observed:
            return None
        first = observed[0]
        at = first["observed_at"]
        require(len({json.dumps(x["body"], sort_keys=True) for x in observed if x["observed_at"] == at}) == 1,
                "SCHEDULED_FACTS_CONFLICT", "Source has conflicting values at this observation time")
        return first

    def financial_versions(self, security, statement, period, *, as_of):
        """Provider-snapshot revisions: unknown first filing history is never implied."""
        records = self._query("filing", security, as_of, key=statement, date=period, source="sina")
        # Preserve repeated content when a source reverts to a prior version.
        result, previous = [], None
        for v in records:
            version = v["body"]["source_revision_id"]
            if version != previous:
                result.append(v)
                previous = version
        return result

    def financial_report(self, security, statement, period, *, as_of):
        """Only actual already-observed content, never a revised field backdated to original filing day."""
        return self._latest(self._query("filing", security, as_of, key=statement, date=period, source="sina"))

    def distribution_events(self, security, *, start, end, as_of, source="sina_actions"):
        require(source in {"sina_actions", "sina_action_detail", "baostock"}, "SCHEDULED_FACTS_QUERY", "Select one action source")
        return self.distributions([security], as_of=as_of, sources=[source], start=start, end=end)

    def distributions(self, securities, *, as_of, sources=("sina_actions", "sina_action_detail", "baostock"),
                      start=None, end=None):
        groups = {}
        for source in sources:
            for v in self._query("distribution", securities, as_of, start=start, end=end, source=source):
                # Older receipts mapped the proposal announcement to implementation.
                # Re-project from the immutable provider fields, not from inferred dates.
                native = v["body"].get("native_fields") or {}
                if source == "baostock" and ("dividPlanAnnounceDate" in native or "dividPlanDate" in native or "dividOperateDate" in native):
                    fields = v["body"]["fields"]
                    for key, column in (("plan_announcement_date", "dividPlanAnnounceDate"),
                                        ("announcement_date", "dividPlanDate")):
                        d = native.get(column)
                        fields[key] = None if d in (None, "", "--", "0000-00-00") else exact_day(d)
                groups.setdefault((source, v["security"], v["key"]), []).append(v)
        # Return supplier representations for downstream source reconciliation; never sum them.
        return sorted((self._latest(v) for v in groups.values()),
                      key=lambda v: (v["security"], v["effective_date"], v["key"], v["source"]))

    def security_status(self, security, day, *, as_of):
        """Daily ST/suspension are known only for explicitly reported days, not carry-forward."""
        return self._latest(self._query("security_status", security, as_of, date=day, source="baostock"))

    def security_statuses(self, securities, start, end, *, as_of):
        groups = {}
        for v in self._query("security_status", securities, as_of, start=start, end=end, source="baostock"):
            groups.setdefault((v["security"], v["effective_date"]), []).append(v)
        return {key: self._latest(v) for key, v in groups.items()}

    def security_lifetimes(self, securities, *, as_of):
        groups = {}
        for v in self._query("security_lifetime", securities, as_of, source="baostock", latest_by_security=True):
            groups.setdefault(v["security"], []).append(v)
        return {sid: self._latest(values) for sid, values in groups.items()}

    def security_lifetime(self, security, day, *, as_of):
        """Use an observed IPO/exit date, not the latest universe's membership for past dates."""
        day = exact_day(day)
        v = self._latest(self._query("security_lifetime", security, as_of, source="baostock"))
        if v is None:
            return None
        dates = v["body"]
        result = (False if (dates["listed_on"] and day < dates["listed_on"]) or
                  (dates["delisted_on"] and day >= dates["delisted_on"])
                  else True if dates["listed_on"] else None)
        return dict(v, listed=result)

    def factor_event(self, security, day, *, as_of, basis="baostock"):
        """Read observed native coefficients only. Not a CMES-normalized factor series."""
        require(basis == "baostock", "SCHEDULED_FACTS_FACTOR_BASIS",
                "BaoStock event factors are not CMES coefficients")
        v = self._latest(self._query("factor", security, as_of, date=day, source=basis))
        require(v is not None, "SCHEDULED_FACTS_FACTOR_MISSING",
                f"No observed {basis} factor for {security} on {day}")
        return dict(v, coefficients={k: Decimal(x) for k, x in v["body"]["coefficients"].items()})

    def action_coverage(self, securities, end, *, as_of):
        return self._query("coverage", securities, as_of, start=end, key="sina_actions",
                           source="sina", latest_by_security=True)

    def coverage(self, security, days, *, as_of):
        return self._query("coverage", security, as_of, date=days)

    def factor_bridge_observations(self, securities, start, end, *, as_of):
        """Read revision-aware Bao observations; the bridge, not the facts API, proves equivalence."""
        from ashare_data.providers.factor_bridge import KEY

        def group(values):
            grouped = {}
            for item in values:
                grouped.setdefault((item["security"], item["effective_date"]), []).append(item)
            return {k: self._latest(items) for k, items in grouped.items()}

        events = group(self._query("factor", securities, as_of, key="bao_native", start=start,
                                   end=end, source="baostock"))
        by_security = {}
        for (security, day), value in events.items():
            by_security.setdefault(security, {})[day] = value
        coverage = group(self._query("coverage", securities, as_of, key=KEY, start=start,
                                     end=end, source="baostock"))
        return by_security, coverage
