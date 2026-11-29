"""Conservative CMES/BaoStock splice of raw-relative adjustment factors."""
import re
from decimal import Decimal, InvalidOperation, localcontext

from ashare_data.core.model import digest, require
from ashare_data.providers.cmes import CMESFactorView, _positive
from ashare_data.storage.scheduled_facts import instant, row

KEY = "bao_factor_daily_scope"
FIELDS = {"code", "dividOperateDate", "foreAdjustFactor", "backAdjustFactor", "adjustFactor"}
TOLERANCE = Decimal("0.00005")


def bao_factor_coverage(day, batches, known):
    """Certify only dated roster members and a complete, well-formed event feed."""
    from ashare_data.providers.scheduled_facts import equity_security

    f = batches.get("query_daily_adjust_factor", {})
    r = batches.get("query_all_stock", {})
    if not (f.get("status") == r.get("status") == "ok"
            and f.get("request") == {"method": "query_daily_adjust_factor", "params": {"date": day}}
            and r.get("request") == {"method": "query_all_stock", "params": {"day": day}}
            and set(f.get("fields", ())) == FIELDS):
        return []
    if instant(f["observed_at"]) < instant(day + "T15:00:00+08:00"):
        return []
    roster = {equity_security(x.get("code")) for x in r["rows"]} & known.keys()
    seen_codes, seen = set(), set()
    for native in f["rows"]:
        code = native.get("code")
        try:
            if (not isinstance(code, str) or not re.fullmatch(r"(sh|sz|bj)\.[0-9]{6}", code)
                    or code in seen_codes or native.get("dividOperateDate") != day
                    or not all((number := Decimal(str(native[k]))).is_finite() and number > 0
                               for k in FIELDS - {"code", "dividOperateDate"})):
                return []
        except (KeyError, InvalidOperation):
            return []
        seen_codes.add(code)
        # The actual all-market endpoint mixes stocks and ETFs. Well-formed
        # non-equity events are outside this stock certificate, not missing data.
        if security := equity_security(code):
            seen.add(security)
    observed = max(instant(f["observed_at"]), instant(r["observed_at"]))
    return [row("coverage", security, KEY, day, observed, "baostock", f["capture_sha256"],
                {"event_expected": security in seen, "roster_sha256": r["capture_sha256"]})
            for security in sorted(roster)]


class _SplicedFactors(CMESFactorView):
    def __init__(self, original, through, changes):
        self.dataset_id = original.dataset_id
        self._document = {"through": through}
        self._events = {sid: list(series) + changes.get(sid, [])
                        for sid, series in original._events.items()}
        self._dates = {sid: [event["date"] for event in series]
                       for sid, series in self._events.items()}


def _evidence(item):
    return {k: item[k] for k in ("effective_date", "observed_at", "asset_sha256", "record_sha256")}


def adjust_with_bridge(raw, factors, *, adjustment, basis_date, facts, session_days, as_of, release):
    """Use only known-at-cutoff evidence in the same pinned release; never infer from price."""
    if basis_date <= factors.through or not raw["rows"]:
        return factors.adjust_prices(raw, adjustment=adjustment, basis_date=basis_date)
    securities = sorted({r["security"] for r in raw["rows"]})
    required = [d for d in session_days if factors.through < d <= basis_date]
    require(required and required[-1] == basis_date, "CMES_FACTOR_SCOPE",
            "No exact exchange session at the extended adjustment basis")
    cmes = {sid: factors._events.get(sid, []) for sid in securities}
    require(all(len(events) >= 2 for events in cmes.values()), "CMES_FACTOR_BRIDGE_OVERLAP",
            "No meaningful same-security CMES overlap")
    lower = min(events[-2]["date"] for events in cmes.values())
    events, coverage = facts.factor_bridge_observations(securities, lower, basis_date, as_of=as_of)
    changes, evidence = {}, {}
    with localcontext() as ctx:
        ctx.prec = 40
        for sid, series in cmes.items():
            a, b = series[-2:]
            sid_events = events.get(sid, {})
            overlap = [d for d in sorted(sid_events) if a["date"] <= d <= factors.through]
            require(overlap == [a["date"], b["date"]], "CMES_FACTOR_BRIDGE_OVERLAP",
                    "BaoStock and CMES must share consecutive effective events through the CMES cutoff", {"security": sid})
            e1, e2 = (sid_events[d] for d in overlap)
            ba = _positive(e1["body"]["coefficients"]["backAdjustFactor"])
            bb = _positive(e2["body"]["coefficients"]["backAdjustFactor"])
            ca, cb = _positive(a["hfq_factor"]), _positive(b["hfq_factor"])
            require(abs(cb / ca - 1) > TOLERANCE and abs((bb / ba) / (cb / ca) - 1) <= TOLERANCE,
                    "CMES_FACTOR_BRIDGE_RATIO", "Cross-source raw-relative factor jump disagrees or is not meaningful",
                    {"security": sid})
            scale = cb / bb
            sequence, certificates, used = [], [], [e1, e2]
            require(not ({d for d in sid_events if d >= a["date"]} - set(required) - set(overlap)), "CMES_FACTOR_BRIDGE_COVERAGE",
                    "A BaoStock factor is outside the pinned exchange calendar", {"security": sid})
            # The overlap's terminal event must remain the active coefficient through
            # the handoff; require intervening Bao sessions too, not only the extension.
            certified_days = [d for d in session_days if b["date"] <= d <= basis_date]
            require(b["date"] in certified_days, "CMES_FACTOR_BRIDGE_COVERAGE",
                    "Overlap does not belong to the pinned exchange calendar", {"security": sid})
            for day in certified_days:
                proof = coverage.get((sid, day))
                event = sid_events.get(day)
                require(proof is not None and proof["body"].get("event_expected") is (event is not None)
                        and (event is None or proof["asset_sha256"] == event["asset_sha256"]),
                        "CMES_FACTOR_BRIDGE_COVERAGE",
                        "BaoStock factor source has no unambiguous dated capture for this session",
                        {"security": sid, "date": day})
                certificates.append({**_evidence(proof), "roster_sha256": proof["body"]["roster_sha256"]})
                if event is not None and day > factors.through:
                    used.append(event)
                    value = _positive(event["body"]["coefficients"]["backAdjustFactor"]) * scale
                    sequence.append({"date": day, "hfq_factor": str(value)})
            changes[sid] = sequence
            evidence[sid] = {"overlap_cmes_dates": overlap, "scale": str(scale),
                             "events": [_evidence(e) for e in used], "coverage": certificates}
    result = _SplicedFactors(factors, basis_date, changes).adjust_prices(
        raw, adjustment=adjustment, basis_date=basis_date)
    result["adjustment"]["bridge"] = {"schema": "ad.cmes-bao-factor-bridge.v1",
        "historical_pit": False, "bao_observed_as_of": instant(as_of), "release": release,
        "cmes_nominal_through": factors.through, "relative_ratio_tolerance": str(TOLERANCE),
        "securities": evidence}
    result["receipt"].pop("receipt_sha256")
    result["receipt"]["receipt_sha256"] = digest(result["receipt"])
    return result
