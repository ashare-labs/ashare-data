"""Bounded outage catch-up: oldest known open days first, no historical rebuild."""

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from ashare_data.storage.daily_increment import (
    COMPLETE_COVERAGE,
    baseline_cutoffs,
    release_observed_dates,
    resolve_base_release,
)


def calendar_from_batches(store, batches):
    batch = batches.get("query_trade_dates", {})
    if batch.get("status") == "ok":
        with store.db:
            for row in batch["rows"]:
                day = date.fromisoformat(row["calendar_date"]).isoformat()
                value = row["is_trading_day"]
                if value not in ("0", "1"):
                    raise ValueError("unknown BaoStock calendar status")
                store.db.execute(
                    "INSERT OR REPLACE INTO calendar VALUES(?,?,?)",
                    (day, int(value), "baostock:" + batch["capture_sha256"]),
                )


def load_base_calendar(store):
    release = resolve_base_release(store.config.get("base_release"))
    if release is None:
        return None
    with release.metadata() as db, store.db:
        for row in db.execute("SELECT date FROM calendar"):
            store.db.execute(
                "INSERT OR IGNORE INTO calendar VALUES(?,1,?)", (row[0], "base:" + release.sha256)
            )
        # Explicit closed days exist in CMES metadata; absence in the open-day table is not closure.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='cmes_calendar'").fetchone():
            for day, opened in db.execute(
                "SELECT trade_date,min(is_open) FROM cmes_calendar WHERE venue IN ('XSHG','XSHE') "
                "GROUP BY trade_date HAVING count(DISTINCT venue)=2 AND min(is_open)=max(is_open)"
            ):
                store.db.execute(
                    "INSERT OR IGNORE INTO calendar VALUES(?,?,?)",
                    (day, opened, "base:" + release.sha256),
                )
    return release


def _expected_equities_for_day(store, watermarks, day, window_start_iso):
    retired_or_unlisted = {
        int(r[0])
        for r in store.db.execute(
            "SELECT instrument_id FROM instruments WHERE instrument_id IS NOT NULL "
            "AND ((delisted_on IS NOT NULL AND delisted_on < ?) OR (listed_on IS NOT NULL AND listed_on > ?))",
            (day, day),
        )
    }
    equity_ids = watermarks["equity_ids"]
    expected_1d = {
        iid
        for iid, (first_d, last_d) in watermarks["spans"]["bars_1d"].items()
        if iid in equity_ids
        and iid not in retired_or_unlisted
        and first_d <= day
        and (day <= last_d or last_d >= window_start_iso)
    } | {
        iid
        for iid, (first_d, last_d) in watermarks["spans"]["bars_1m"].items()
        if iid in equity_ids
        and iid not in retired_or_unlisted
        and first_d <= day <= last_d
    }
    return expected_1d, retired_or_unlisted


def _baseline_day_has_gap(store, release, watermarks, observed, day, window_start_iso):
    if release is None:
        return True
    present_1d = observed["days_by_table"]["bars_1d"].get(day, set())
    if not present_1d:
        return True
    expected_1d, retired_or_unlisted = _expected_equities_for_day(
        store, watermarks, day, window_start_iso
    )
    if not expected_1d or not (expected_1d <= present_1d):
        return True
    has_1m_table = bool(watermarks["spans"]["bars_1m"])
    if has_1m_table:
        if any(d == day for _, d in observed["partial_1m"]):
            return True
        equity_ids = watermarks["equity_ids"]
        suspended_day = {iid for iid, d in observed["daily_suspended"] if d == day}
        span_1m = {
            iid
            for iid, (first_d, last_d) in watermarks["spans"]["bars_1m"].items()
            if iid in equity_ids and iid not in retired_or_unlisted and first_d <= day <= last_d
        }
        expected_1m = (span_1m | (present_1d & equity_ids)) - suspended_day - retired_or_unlisted
        complete_1m_day = observed["complete_days_1m"].get(day, set())
        if not expected_1m or not (expected_1m <= complete_1m_day):
            return True
    gap_meta = release.manifest.get("free_daily_gap_summary", {})
    if day in gap_meta.get("daily_unresolved_gaps", {}) or day in gap_meta.get(
        "minute_unresolved_gaps", {}
    ):
        return True
    return False


def _build_cmes_raw_probe(store, years):
    raw_root = store.config.get("cmes_raw_root")
    if not raw_root:
        return None
    root = Path(raw_root).expanduser()
    if not root.exists():
        return None
    from ashare_data.market.daily_increment import _iter_cmes_raw_candidates
    from ashare_data.providers.daily_sources import equity_security

    cache_path = store.root / "cmes-raw-scan-cache.json"
    raw_cache = json.loads(cache_path.read_bytes()) if cache_path.exists() else {}
    scan_cache = raw_cache if isinstance(raw_cache, dict) else {}
    minute_profile = store.config.get("cmes_minute_profile", "minute-shares-cny")
    by_kind = {"daily": [], "minute": []}
    for table, _prof, child in _iter_cmes_raw_candidates(root.resolve(), years, minute_profile):
        kind = "daily" if table == "bars_1d" else "minute"
        st = child.stat()
        fp = [st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        by_kind[kind].append((str(child), equity_security(child.stem), fp))
    return scan_cache, by_kind


def _cmes_raw_can_supplement_day(cmes_probe, day, incomplete_scopes):
    if cmes_probe is None or not incomplete_scopes:
        return False
    scan_cache, by_kind = cmes_probe
    by_target_kind = {"daily": set(), "minute": set()}
    for sec, kind in incomplete_scopes:
        if kind in by_target_kind:
            by_target_kind[kind].add(sec)
    for kind, secs in by_target_kind.items():
        if not secs:
            continue
        for key, file_sec, fp in by_kind[kind]:
            if file_sec is not None and file_sec not in secs:
                continue
            cached = scan_cache.get(key)
            if not isinstance(cached, dict) or cached.get("fp") != fp:
                return True
            if day not in set(cached.get("days", ())):
                continue
            evaluated = set(cached.get("evaluated", ()))
            target_secs = (file_sec,) if file_sec is not None else tuple(secs)
            if any(f"{day}|{sec}|{kind}" not in evaluated for sec in target_secs):
                return True
    return False


def due_plan(store, now=None, *, fetch_calendar=True):
    now = (now or datetime.now(ZoneInfo("Asia/Shanghai"))).astimezone(ZoneInfo("Asia/Shanghai"))
    latest = now.date() - timedelta(days=int(now.strftime("%H:%M") < store.config["ready_time"]))
    if fetch_calendar:
        from ashare_data.market.daily_increment import bao_batches

        calendar_from_batches(store, bao_batches(store, latest.isoformat()))
    release = load_base_calendar(store)
    if release is not None:
        store.seed([])
    watermarks = baseline_cutoffs(release)
    first = store.db.execute("SELECT min(day) FROM scopes").fetchone()[0]
    window_start = latest - timedelta(days=store.config["retry_window_days"] - 1)
    earliest_candidates = [
        date.fromisoformat(x)
        for x in (first, watermarks["daily_first_date"], watermarks["minute_first_date"])
        if x
    ]
    anchor = min(earliest_candidates) if earliest_candidates else latest
    start = max(anchor, window_start)
    observed = (
        release_observed_dates(release, start_date=start.isoformat(), end_date=latest.isoformat())
        if release is not None and start <= latest
        else None
    )
    candidate_days = [
        (start + timedelta(days=offset)).isoformat()
        for offset in range(max(0, (latest - start).days + 1))
    ]
    cmes_probe = _build_cmes_raw_probe(store, {d[:4] for d in candidate_days})
    ids = dict(store.db.execute("SELECT security,instrument_id FROM instruments"))
    from ashare_data.market.benchmarks import missing_jobs
    from ashare_data.market.daily_increment import _minute_retry_days

    recent_minute_days = set(_minute_retry_days(store, latest.isoformat()))
    days, unknown, benchmark_days = [], [], []
    for day in candidate_days:
        known = store.db.execute("SELECT is_open FROM calendar WHERE day=?", (day,)).fetchone()
        if known is None:
            unknown.append(day)
            continue
        if not known[0]:
            continue
        if missing_jobs(store, day, observed, ids=ids):
            benchmark_days.append(day)
        scopes = store.db.execute("SELECT count(*) FROM scopes WHERE day=?", (day,)).fetchone()[0]
        if not scopes:
            if release is None or _baseline_day_has_gap(
                store, release, watermarks, observed, day, start.isoformat()
            ):
                days.append(day)
            continue
        if release is not None:
            expected_1d, _ = _expected_equities_for_day(
                store, watermarks, day, start.isoformat()
            )
            scoped_iids = {
                int(r[0])
                for r in store.db.execute(
                    "SELECT i.instrument_id FROM scopes s JOIN instruments i USING(security) "
                    "WHERE s.day=? AND i.instrument_id IS NOT NULL",
                    (day,),
                )
            }
            if expected_1d and not (expected_1d <= scoped_iids):
                days.append(day)
                continue
        cov_rows = store.db.execute(
            "SELECT security, kind, state FROM coverage WHERE day=? AND kind!='benchmark'", (day,)
        ).fetchall()
        jobs = [r[0] for r in store.db.execute("SELECT state FROM jobs WHERE day=? AND kind!='benchmark'", (day,))]
        # Prioritize retryable minute gaps while they may still exist in a rolling source.
        retryable = {"not_yet_available", "source_unavailable"}
        minute_retryable = retryable | {"partial", "quality_gap", "empty_unknown"}
        if (
            len(jobs) != scopes * 3
            or any(s not in {"done", "not_applicable"} for s in jobs)
            or any(kind in {"daily", "factor"} and state in retryable
                   or kind == "minute" and day in recent_minute_days and state in minute_retryable
                   for _, kind, state in cov_rows)
        ):
            days.append(day)
            continue
        incomplete_scopes = {
            (sec, kind)
            for sec, kind, st in cov_rows
            if kind in {"daily", "minute"} and st not in COMPLETE_COVERAGE
        }
        if observed is not None:
            for sec, kind, st in cov_rows:
                iid = ids.get(sec)
                if (
                    kind == "minute"
                    and st == "baseline_covered"
                    and iid is not None
                    and (int(iid), day) in observed["partial_1m"]
                ):
                    incomplete_scopes.add((sec, "minute"))
        if _cmes_raw_can_supplement_day(cmes_probe, day, incomplete_scopes):
            days.append(day)
    deferred = [
        r[0]
        for r in store.db.execute(
            "SELECT DISTINCT day FROM jobs WHERE day<? AND state NOT IN ('done','not_applicable') ORDER BY day",
            (start.isoformat(),),
        )
    ]
    return dict(
        days=days,
        benchmark_days=benchmark_days,
        priority="oldest_first_before_rolling_window_expires",
        calendar_unknown=unknown,
        before_source_ready_time=now.strftime("%H:%M") < store.config["ready_time"],
        deferred_older_days=deferred,
        deferred_is_not_proof_of_source_expiry=True,
        baseline_daily_last_date=watermarks["daily_last_date"],
        baseline_minute_last_date=watermarks["minute_last_date"],
        lookback_calendar_days=store.config["retry_window_days"],
        latest_ready_day=latest.isoformat(),
    )


def historical_members(store, day, current, batches):
    """Use a dated source list when available; label extrapolated membership unknown."""
    from ashare_data.providers.daily_sources import equity_security

    dated = batches.get("query_all_stock", {})
    proven = {}
    if dated.get("status") == "ok":
        for row in dated["rows"]:
            security = equity_security(row.get("code"))
            if security:
                proven[security] = dict(
                    security=security, name=row.get("code_name"), source="baostock_dated_membership"
                )
    candidates = {r["security"]: r for r in current}
    prior = store.db.execute("SELECT max(day) FROM scopes WHERE day<?", (day,)).fetchone()[0]
    if prior:
        for row in store.db.execute(
            "SELECT i.security,i.name FROM scopes s JOIN instruments i USING(security) WHERE s.day=? AND s.expected_state!='not_applicable'",
            (prior,),
        ):
            candidates.setdefault(row["security"], dict(row, source="prior_membership"))
    candidates.update(proven)
    with store.db:
        for security, row in candidates.items():
            old = store.db.execute("SELECT * FROM instruments WHERE security=?", (security,)).fetchone()
            if old is None:
                store.instrument(security, name=row.get("name"), body=row)
                old = store.db.execute(
                    "SELECT * FROM instruments WHERE security=?", (security,)
                ).fetchone()
            outside = (
                old["listed_on"]
                and day < old["listed_on"]
                or old["delisted_on"]
                and day > old["delisted_on"]
            )
            expected = "not_applicable" if outside else "expected" if security in proven else "unknown"
            store.db.execute(
                "INSERT INTO scopes VALUES(?,?,?,?) ON CONFLICT(day,security) DO UPDATE SET "
                "expected_state=excluded.expected_state,source=excluded.source WHERE scopes.expected_state='unknown'",
                (day, security, expected, row["source"]),
            )
            for kind in ("daily", "minute", "factor"):
                state = "not_applicable" if outside else "pending"
                store.db.execute(
                    "INSERT OR IGNORE INTO jobs(day,security,kind,state) VALUES(?,?,?,?)",
                    (day, security, kind, state),
                )
                if outside:
                    store.cover(day, security, kind, dict(state="not_applicable", observed_count=0))


def retry_not_ready(store, day):
    with store.db:
        rows = store.db.execute(
            "SELECT c.security,c.kind,j.completed_at,j.state FROM coverage c JOIN jobs j USING(day,security,kind) "
            "WHERE c.day=? AND c.state='not_yet_available' AND j.state IN ('done','pending')",
            (day,),
        ).fetchall()
        for security, kind, completed, job_state in rows:
            daily = store.db.execute(
                "SELECT body FROM coverage WHERE day=? AND security=? AND kind='daily'",
                (day, security),
            ).fetchone()
            evidence = json.loads(daily[0]) if daily else {}
            status = evidence.get("tradestatus") or evidence.get(
                "trading_status_evidence", {}
            ).get("tradestatus")
            if kind == "minute" and status == "0":
                store.db.execute(
                    "UPDATE jobs SET state='pending',error='source_status_recheck' WHERE day=? AND security=? AND kind=?",
                    (day, security, kind),
                )
            elif (
                job_state == "done"
                and completed
                and (datetime.now(ZoneInfo("UTC")) - datetime.fromisoformat(completed)).total_seconds()
                >= 3600
            ):
                store.db.execute(
                    "UPDATE jobs SET state='pending',error='refresh_not_ready' WHERE day=? AND security=? AND kind=?",
                    (day, security, kind),
                )


def known_complete(store, day, kind):
    rows = store.db.execute(
        "SELECT s.expected_state,c.state FROM scopes s LEFT JOIN coverage c ON c.day=s.day "
        "AND c.security=s.security AND c.kind=? WHERE s.day=?",
        (kind, day),
    ).fetchall()
    return bool(rows) and all(r[0] != "unknown" and r[1] in COMPLETE_COVERAGE for r in rows)
