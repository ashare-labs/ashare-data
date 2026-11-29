"""Finite, recoverable all-market update orchestration; never changes deployment."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import date, datetime, timedelta
import gzip
import hashlib
import json
from pathlib import Path
from threading import Event
import re
import signal
import time
from urllib.parse import urlencode, parse_qs, urlsplit
from zoneinfo import ZoneInfo

from ashare_data.market.increment import exact_number, normalize_values, sohu_capture
from ashare_data.providers.baostock_receipt.baostock_daily import DailySession
from ashare_data.providers.baostock_receipt.capture import utc_now
from ashare_data.providers.cmes import native_security
from ashare_data.providers.daily_sources import (
    universe, seed_files, equity_security, fetch_minute, assess_minutes, session_labels, IncrementHTTP,
)
from ashare_data.providers.daily_sources import SourceBlocked
from ashare_data.storage.daily_increment import (
    IncrementStore,
    release_observed_dates,
    resolve_base_release,
)
from ashare_data.storage.market_release import atomic_write, canonical


def emit(event, **value):
    print(json.dumps({"at": utc_now(), "event": event, **value}, ensure_ascii=False), flush=True)


def load_bao(capture):
    body = gzip.decompress(Path(capture["capture_path"]).read_bytes())
    if hashlib.sha256(body).hexdigest() != capture["capture_sha256"]:
        raise ValueError("retained BaoStock capture changed")
    return dict(json.loads(body), **capture)


def bao_batches(store, day, *, retry=False):
    root = store.root / "runs" / day
    path = root / "baostock-index.json"
    index = json.loads(path.read_bytes()) if path.exists() else {}
    failure_path = root / "baostock-failure.json"
    failure = json.loads(failure_path.read_bytes()) if failure_path.exists() else None
    requests = {
        "query_stock_basic": {"code": "", "code_name": ""},
        "query_all_stock": {"day": day},
        "query_daily_history_k_AStock": {"date": day},
        "query_daily_adjust_factor": {"date": day},
        "query_trade_dates": {"start_date": (date.fromisoformat(day) - timedelta(days=store.config["retry_window_days"])).isoformat(), "end_date": day},
    }
    pending = {}
    is_open = store.db.execute("SELECT is_open FROM calendar WHERE day=?", (day,)).fetchone()
    open_day = bool(is_open and is_open[0] == 1)
    for m, p in requests.items():
        entry = index.get(m)
        if entry is None:
            pending[m] = p
        elif entry["status"] != "ok" and (retry or time.time() >= entry.get("retry_after_epoch", 0)):
            pending[m] = p
        elif (
            open_day
            and m in {"query_daily_history_k_AStock", "query_all_stock"}
            and entry.get("row_count", 1) == 0
            and (retry or time.time() >= entry.get("empty_retry_after_epoch", 0))
        ):
            pending[m] = p
    if pending and (retry or not failure or time.time() >= failure["retry_after_epoch"]):
        try:
            with DailySession(store.config["sdk_path"], root / "baostock",
                              timeout=store.config["timeout"],
                              quota_path=store.root / "baostock-quota.sqlite3") as session:
                for method, params in pending.items():
                    value = session.query(method, params)
                    index[method] = {k: value[k] for k in ("capture_path", "capture_sha256", "status", "error", "fields")}
                    index[method]["row_count"] = len(value["rows"])
                    index[method]["retry_after_epoch"] = time.time() + 900 if value["status"] != "ok" else None
                    index[method]["empty_retry_after_epoch"] = (
                        time.time() + 900 if value["status"] == "ok" and not value["rows"] else None
                    )
                    atomic_write(path, canonical(index))
                    emit("baostock_batch", method=method, state=value["status"], rows=len(value["rows"]), error=value["error"])
        except Exception as error:
            failure = dict(error=str(error), observed_at=utc_now(), retry_after_epoch=time.time() + 900)
            atomic_write(failure_path, canonical(failure))
            emit("baostock_unavailable", **failure)
    return {m: load_bao(v) for m, v in index.items()}


def mark_baseline_covered(store, day):
    release = resolve_base_release(store.config.get("base_release"))
    if release is None:
        return 0
    observed = release_observed_dates(release, start_date=day, end_date=day)
    if not observed["bars_1d"] and not observed["complete_1m"]:
        return 0
    ids = dict(store.db.execute("SELECT security,instrument_id FROM instruments"))
    marked = 0
    with store.db:
        for kind, covered_set in (
            ("daily", observed["bars_1d"]),
            ("minute", observed["complete_1m"] | observed["daily_suspended"]),
        ):
            if not covered_set:
                continue
            for job in store.pending(day, kind):
                iid = ids.get(job["security"])
                if iid is not None and (int(iid), day) in covered_set:
                    store.cover(
                        day,
                        job["security"],
                        kind,
                        dict(
                            state="baseline_covered",
                            observed_count=0,
                            source="cmes_baseline",
                            baseline_release_id=release.release_id,
                            verified_trade_date=day,
                        ),
                    )
                    store.finish(day, job["security"], kind)
                    marked += 1
    return marked


def _iter_cmes_raw_candidates(root: Path, years: set[str], minute_profile: str):
    """Yield (table, default_profile, file_path) across split_daily, new_stock_minutes, and a_stock_1min."""
    split_dir = root / "packages" / "split_daily"
    if split_dir.is_dir():
        for child in sorted(split_dir.iterdir()):
            if not child.name.startswith(".") and child.is_file() and child.suffix.lower() in {".zip", ".csv"}:
                yield "bars_1d", "daily-lots-kcny", child

    for folder_name in ("new_stock_minutes", "a_stock_1min"):
        folder = root / "packages" / folder_name
        if not folder.is_dir():
            continue
        for child in sorted(folder.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_file() and child.suffix.lower() in {".zip", ".csv"}:
                yield "bars_1m", minute_profile, child
            elif child.is_dir() and child.name == "by-year":
                for year_dir in sorted(child.iterdir()):
                    if not year_dir.is_dir() or year_dir.name.startswith("."):
                        continue
                    if years and re.fullmatch(r"\d{4}", year_dir.name) and year_dir.name not in years:
                        continue
                    for sub in sorted(year_dir.iterdir()):
                        if not sub.name.startswith(".") and sub.is_file() and sub.suffix.lower() in {".zip", ".csv"}:
                            yield "bars_1m", minute_profile, sub
            elif child.is_dir():
                if years and re.fullmatch(r"\d{4}", child.name) and child.name not in years:
                    continue
                for sub in sorted(child.iterdir()):
                    if not sub.name.startswith(".") and sub.is_file() and sub.suffix.lower() in {".zip", ".csv"}:
                        yield "bars_1m", minute_profile, sub


def _minute_label_local(label_val):
    if hasattr(label_val, "astimezone"):
        return label_val.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    text = str(label_val or "")
    if "T" in text or "+" in text[10:]:
        return datetime.fromisoformat(text).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    return text[:19]


def _resolve_cmes_minute_profile(asset_sha, base_release, default_profile):
    if base_release is not None:
        unit_contracts = base_release.manifest.get("unit_contracts", {})
        for prof_name in ("minute-shares-cny", "minute-lots-cny"):
            if asset_sha in set(unit_contracts.get(prof_name, {}).get("source_sha256", [])):
                return prof_name
    return default_profile


def _base_equity_members(base_release):
    if base_release is None:
        return {}
    out = {}
    for sid in sorted(base_release.identifiers):
        info = base_release.instruments.get(sid, {})
        if info.get("asset_class", "equity") == "equity" and (
            sid.endswith((".XSHG", ".XSHE", ".BJ", ".XBSE", ".XBEI")) or sid.startswith("BJ.")
        ):
            out[sid] = {
                "security": sid,
                "name": info.get("name"),
                "source": "base_release_membership",
            }
    return out


def supplement_cmes_raw(store, days):
    raw_root = store.config.get("cmes_raw_root")
    if not raw_root or not days or not Path(raw_root).expanduser().exists():
        return {"scanned_files": 0, "adopted_daily_rows": 0, "adopted_minute_rows": 0}
    from ashare_data.providers import cmes

    day_set = {str(d)[:10] for d in days}
    years = {d[:4] for d in day_set}
    base = resolve_base_release(store.config.get("base_release"))
    if base is not None:
        store.seed([])
    observed = (
        release_observed_dates(base, start_date=min(day_set), end_date=max(day_set))
        if base is not None
        else {
            "bars_1d": set(),
            "bars_1m": set(),
            "complete_1m": set(),
            "partial_1m": {},
            "daily_suspended": set(),
        }
    )
    if base is not None:
        base_members = list(_base_equity_members(base).values())
        if base_members:
            ids_boot = dict(store.db.execute("SELECT security,instrument_id FROM instruments"))
            for d in sorted(day_set):
                if store.db.execute("SELECT count(*) FROM scopes WHERE day=?", (d,)).fetchone()[0] == 0:
                    store.plan(d, base_members)
                    mark_baseline_covered(store, d)
                    with store.db:
                        for m in base_members:
                            sec = m["security"]
                            iid = ids_boot.get(sec)
                            if iid is not None and (int(iid), d) in observed["bars_1d"]:
                                store.cover(
                                    d,
                                    sec,
                                    "factor",
                                    {
                                        "state": "baseline_covered",
                                        "observed_count": 0,
                                        "source": "cmes_baseline",
                                        "baseline_release_id": base.release_id,
                                        "verified_trade_date": d,
                                    },
                                )
                                store.finish(d, sec, "factor")

    ids = dict(store.db.execute("SELECT security,instrument_id FROM instruments"))
    recoverable_states = (
        "partial",
        "window_expired",
        "empty_unknown",
        "source_unavailable",
        "not_yet_available",
        "quality_gap",
    )
    pending_by_kind = {
        "daily": {(r["day"], r["security"]) for d in day_set for r in store.pending(d, "daily")},
        "minute": {(r["day"], r["security"]) for d in day_set for r in store.pending(d, "minute")},
    }
    placeholders = ",".join("?" for _ in day_set)
    marks = ",".join("?" for _ in recoverable_states)
    for d_cov, sec_cov, kind_cov in store.db.execute(
        f"SELECT day, security, kind FROM coverage WHERE day IN ({placeholders}) "
        f"AND kind IN ('daily','minute') AND state IN ({marks})",
        [*sorted(day_set), *recoverable_states],
    ):
        pending_by_kind[kind_cov].add((d_cov, sec_cov))
    if observed["partial_1m"]:
        for d_cov, sec_cov in store.db.execute(
            f"SELECT day, security FROM coverage WHERE day IN ({placeholders}) "
            "AND kind='minute' AND state='baseline_covered'",
            sorted(day_set),
        ):
            iid = ids.get(sec_cov)
            if iid is not None and (int(iid), d_cov) in observed["partial_1m"]:
                pending_by_kind["minute"].add((d_cov, sec_cov))
    if not pending_by_kind["daily"] and not pending_by_kind["minute"]:
        return {"scanned_files": 0, "adopted_daily_rows": 0, "adopted_minute_rows": 0}

    cache_path = store.root / "cmes-raw-scan-cache.json"
    raw_cache = json.loads(cache_path.read_bytes()) if cache_path.exists() else {}
    scan_cache = raw_cache if isinstance(raw_cache, dict) else {}
    cache_dirty = False
    root = Path(raw_root).expanduser().resolve()
    minute_profile = store.config.get("cmes_minute_profile", "minute-shares-cny")
    scanned = daily_added = minute_added = 0

    for table, default_profile, child in _iter_cmes_raw_candidates(root, years, minute_profile):
        kind = "daily" if table == "bars_1d" else "minute"
        if not pending_by_kind[kind]:
            continue
        file_sec = equity_security(child.stem)
        if file_sec and not any(sec == file_sec for _, sec in pending_by_kind[kind]):
            continue
        st = child.stat()
        fp = [st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        key = str(child)
        cached = scan_cache.get(key)
        same_fp = isinstance(cached, dict) and cached.get("fp") == fp
        prev_evaluated = set(cached.get("evaluated", ())) if same_fp else set()
        if same_fp:
            cached_days = set(cached.get("days", ()))
            overlap_days = day_set & cached_days
            if not overlap_days:
                continue
            if not any(
                d in overlap_days
                and (file_sec is None or sec == file_sec)
                and f"{d}|{sec}|{kind}" not in prev_evaluated
                for d, sec in pending_by_kind[kind]
            ):
                continue

        asset_probe = cmes.source_asset(child, kind="bars", profile=default_profile)
        profile = (
            default_profile
            if table == "bars_1d"
            else _resolve_cmes_minute_profile(asset_probe["sha256"], base, default_profile)
        )
        asset = (
            asset_probe
            if profile == default_profile
            else cmes.source_asset(child, kind="bars", profile=profile)
        )
        scanned += 1
        freq = "1d" if table == "bars_1d" else "1m"
        covered_in_base = observed["bars_1d"] if table == "bars_1d" else observed["complete_1m"]
        all_file_days = set()
        grouped = {}
        rejected_by_scope = {}
        for row in cmes.bar_rows(child, profile=profile):
            t_day = str(row.get("trade_date") or "")[:10]
            if t_day:
                all_file_days.add(t_day)
            if t_day not in day_set:
                continue
            sec = row.get("security")
            if not sec or (t_day, sec) not in pending_by_kind[kind]:
                continue
            iid = ids.get(sec)
            if iid is not None and (int(iid), t_day) in covered_in_base:
                continue
            if row["disposition"] == "adopted":
                grouped.setdefault((t_day, sec), []).append(row)
            elif row["disposition"] in {"quarantined", "format_rejected"}:
                rejected_by_scope.setdefault((t_day, sec), []).append(row)

        overlap_now = day_set & all_file_days
        evaluated_now = {
            f"{d}|{sec}|{kind}"
            for d, sec in list(pending_by_kind[kind])
            if d in overlap_now and (file_sec is None or sec == file_sec)
        }
        scopes_touched = sorted(set(grouped) | set(rejected_by_scope))
        if scopes_touched:
            with store.db:
                asset_sha = store.capture(dict(asset, sha256=asset["sha256"]))
                for t_day, sec in scopes_touched:
                    if (t_day, sec) not in pending_by_kind[kind]:
                        continue
                    rows = grouped.get((t_day, sec), [])
                    bad_rows = rejected_by_scope.get((t_day, sec), [])
                    changes = Counter()
                    for row in rows:
                        values = {
                            k: str(row[k]) if row.get(k) is not None else None
                            for k in (
                                "open_price",
                                "high_price",
                                "low_price",
                                "close_price",
                                "volume_shares",
                                "turnover_cny",
                                "preclose",
                            )
                        }
                        if row.get("label_at") is not None:
                            values["label_at"] = (
                                row["label_at"].isoformat()
                                if hasattr(row["label_at"], "isoformat")
                                else str(row["label_at"])
                            )
                        changes.update(
                            store.observe(
                                "cmes",
                                freq,
                                sec,
                                t_day,
                                values,
                                asset_sha,
                                row["source_row"],
                                asset["observed_at"],
                            )
                        )
                    for bad in bad_rows:
                        store.rejected(t_day, sec, kind, asset_sha, bad)

                    if table == "bars_1d":
                        cov_state = (
                            "quality_gap"
                            if (bad_rows or changes["conflict"])
                            else ("complete" if rows else "empty_unknown")
                        )
                        store.cover(
                            t_day,
                            sec,
                            "daily",
                            dict(
                                state=cov_state,
                                observed_count=len(rows),
                                source="cmes",
                                profile=profile,
                                source_asset_id=asset_sha,
                                source_locator=str(child.relative_to(root)),
                                input_rows=len(rows) + len(bad_rows),
                                adopted=changes["added"],
                                equal_duplicate=changes["duplicate"],
                                quarantined=len(bad_rows),
                                normalization_changes=dict(changes),
                            ),
                        )
                        store.finish(t_day, sec, "daily")
                        if cov_state == "complete":
                            pending_by_kind["daily"].discard((t_day, sec))
                        daily_added += changes["added"]
                    else:
                        labels = {
                            _minute_label_local(r[0])
                            for r in store.db.execute(
                                "SELECT label_at FROM observations WHERE source='cmes' "
                                "AND frequency='1m' AND security=? AND trade_date=?",
                                (sec, t_day),
                            )
                            if r[0]
                        }
                        expected_grid = session_labels(t_day)
                        missing = sorted(expected_grid - labels)
                        if bad_rows or changes["conflict"]:
                            cov_state = "quality_gap"
                        elif not labels:
                            cov_state = "empty_unknown"
                        elif not missing:
                            cov_state = "complete"
                        else:
                            cov_state = "partial"
                        store.cover(
                            t_day,
                            sec,
                            "minute",
                            dict(
                                state=cov_state,
                                observed_count=len(labels),
                                expected_regular_labels=240,
                                missing_regular_labels=len(missing),
                                missing_labels=missing,
                                extra_labels=sorted(labels - expected_grid),
                                source="cmes",
                                profile=profile,
                                source_asset_id=asset_sha,
                                source_locator=str(child.relative_to(root)),
                                input_rows=len(rows) + len(bad_rows),
                                adopted=changes["added"],
                                equal_duplicate=changes["duplicate"],
                                resolved_unused=0,
                                quarantined=sum(r["disposition"] == "quarantined" for r in bad_rows),
                                format_rejected=sum(r["disposition"] == "format_rejected" for r in bad_rows),
                                normalization_changes=dict(changes),
                            ),
                        )
                        store.finish(t_day, sec, "minute")
                        if cov_state == "complete":
                            pending_by_kind["minute"].discard((t_day, sec))
                        minute_added += changes["added"]

        scan_cache[key] = {
            "fp": fp,
            "days": sorted(all_file_days),
            "evaluated": sorted(prev_evaluated | evaluated_now),
        }
        cache_dirty = True

    if cache_dirty:
        atomic_write(cache_path, canonical(scan_cache))
    summary = {
        "scanned_files": scanned,
        "adopted_daily_rows": daily_added,
        "adopted_minute_rows": minute_added,
    }
    if scanned or daily_added or minute_added:
        emit("cmes_raw_supplement", **summary)
    return summary


def prepare_close_scope(store, day, http, base=None):
    """Capture time-sensitive windows first, even when live membership is down."""
    path = store.root / "runs" / day / "universe.json"
    members = None
    if path.exists():
        members = json.loads(path.read_bytes())
    else:
        try:
            members = universe(http)
        except Exception as error:
            emit("close_universe_unavailable", day=day, error=str(error))
        else:
            atomic_write(path, canonical(members))
            emit("universe", securities=len(members["rows"]))
    inventory = seed_files(store.config["seed_directory"]) if store.config.get("seed_directory") else []
    store.seed(inventory)
    selected = _base_equity_members(base)
    if members is None:
        prior = store.db.execute("SELECT max(day) FROM scopes WHERE day<?", (day,)).fetchone()[0]
        for row in store.db.execute(
            "SELECT i.security,i.name FROM scopes s JOIN instruments i USING(security) "
            "WHERE s.day=? AND s.expected_state!='not_applicable'", (prior,),
        ):
            selected[row["security"]] = dict(row, source="prior_membership")
        retired = {
            row[0] for row in store.db.execute(
                "SELECT security FROM instruments WHERE delisted_on IS NOT NULL AND delisted_on<?",
                (day,),
            )
        }
        selected = {key: value for key, value in selected.items() if key not in retired}
        if not selected:
            raise RuntimeError("No live or retained equity universe for postclose collection")
        store.plan(day, list(selected.values()))
        with store.db:
            store.db.execute(
                "UPDATE scopes SET expected_state='unknown' "
                "WHERE day=? AND source IN ('prior_membership','base_release_membership')", (day,),
            )
        emit("close_provisional_universe", day=day, securities=len(selected))
    else:
        selected.update({r["security"]: r for r in members["rows"]})
        store.plan(day, list(selected.values()))
        with store.db:
            for receipt in members["receipts"]:
                store.capture(dict(receipt, path=str(http.root / "raw" / (receipt["sha256"] + ".gz"))))
    mark_baseline_covered(store, day)
    # Leave the expensive CMES raw package scan for the evening pass.

def prepare(store, day, http, *, retry_sources=False):
    path = store.root / "runs" / day / "universe.json"
    if path.exists():
        members = json.loads(path.read_bytes())
    else:
        members = universe(http)
        atomic_write(path, canonical(members))
        emit("universe", securities=len(members["rows"]),
             venues=dict(Counter("BJ" if r["security"].startswith("BJ.") else r["security"][-4:] for r in members["rows"])))
    inventory = seed_files(store.config["seed_directory"]) if store.config.get("seed_directory") else []
    store.seed(inventory)
    batches = bao_batches(store, day, retry=retry_sources)
    from ashare_data.market.increment_schedule import calendar_from_batches, load_base_calendar, historical_members
    calendar_from_batches(store, batches)
    base = load_base_calendar(store)
    basics = batches.get("query_stock_basic", {}).get("rows", [])
    dated = batches.get("query_all_stock", {})
    qualified = {r["code"] for r in basics if r.get("type") == "1"}
    selected = _base_equity_members(base)
    selected.update({r["security"]: r for r in members["rows"]})
    supplement = []
    for number, row in enumerate(dated.get("rows", [])):
        security = equity_security(row.get("code"))
        if security and security not in selected and row["code"] in qualified:
            value = dict(security=security, name=row.get("code_name"), source="baostock_dated_membership",
                         source_asset_id=dated["capture_sha256"], source_row=number,
                         observed_at=dated["observed_at"], membership_date=day)
            selected[security] = value
            supplement.append(value)
    if supplement:
        atomic_write(path.with_name("universe-supplement.json"), canonical(dict(day=day, rows=supplement)))
    if day < datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat():
        historical_members(store, day, list(selected.values()), batches)
    else:
        store.plan(day, list(selected.values()), basics)
    with store.db:
        for receipt in members["receipts"]:
            store.capture(dict(receipt, path=str(http.root / "raw" / (receipt["sha256"] + ".gz"))))
        for capture in batches.values():
            store.capture({k: v for k, v in capture.items() if k not in {"rows", "frames"}})
    mark_baseline_covered(store, day)
    supplement_cmes_raw(store, [day])
    apply_bao(store, day, batches)
    return batches


def apply_bao(store, day, batches):
    daily = batches.get("query_daily_history_k_AStock", {})
    by_security = {}
    accounting = {}
    daily_counts = Counter(input_rows=len(daily.get("rows", [])), adopted=0, equal_duplicate=0,
                           resolved_unused=len(daily.get("rows", [])), quarantined=0, format_rejected=0)
    for number, row in enumerate(daily.get("rows", [])):
        security = equity_security(row.get("code"))
        if security:
            by_security.setdefault(security, []).append((number, row))
    with store.db:
        for job in store.pending(day, "daily"):
            security = job["security"]
            native = by_security.get(security, [])
            if len(native) != 1:
                continue  # Explicit Sohu supplement or a visible missing task.
            number, row = native[0]
            daily_counts["resolved_unused"] -= 1
            try:
                if row.get("date") != day or row.get("adjustflag") != "3":
                    raise ValueError("BaoStock daily date/basis mismatch")
                values = normalize_values(row)
                values.update(preclose=exact_number(row["preclose"]) if row.get("preclose") else None,
                              tradestatus=row.get("tradestatus"), is_st=row.get("isST"))
                result = store.observe("baostock", "1d", security, day, values,
                                       daily["capture_sha256"], number, daily["observed_at"])
                state = "quality_gap" if result["conflict"] else "complete"
                store.cover(day, security, "daily", dict(state=state, observed_count=1,
                            source="baostock", unit_contract="raw CNY prices; shares; CNY amount",
                            tradestatus=values["tradestatus"], source_asset_id=daily["capture_sha256"],
                            input_rows=1, adopted=1, **result))
                store.finish(day, security, "daily")
                daily_counts["adopted" if result["added"] else "equal_duplicate"] += 1
            except (ValueError, KeyError) as error:
                daily_counts["quarantined"] += 1
                store.rejected(day, security, "daily", daily["capture_sha256"],
                               dict(source_row=number, native=row, reason=str(error)))
                store.cover(day, security, "daily", dict(state="quality_gap", observed_count=0, reason=str(error)))
                store.finish(day, security, "daily", error=str(error))
        factors = batches.get("query_daily_adjust_factor", {})
        factor_counts = Counter(input_rows=len(factors.get("rows", [])), adopted=0, equal_duplicate=0,
                                resolved_unused=len(factors.get("rows", [])), quarantined=0, format_rejected=0)
        grouped = {}
        for number, row in enumerate(factors.get("rows", [])):
            security = equity_security(row.get("code"))
            if security:
                grouped.setdefault(security, []).append((number, row))
        dated = {equity_security(r.get("code")) for r in batches.get("query_all_stock", {}).get("rows", [])}
        date_scoped = (factors.get("status") == "ok" and
                       set(factors.get("fields", [])) == {"code", "dividOperateDate", "foreAdjustFactor", "backAdjustFactor", "adjustFactor"} and
                       all(r.get("dividOperateDate") == day for r in factors.get("rows", [])))
        for job in store.pending(day, "factor"):
            security = job["security"]
            if factors.get("status") != "ok":
                store.cover(day, security, "factor", dict(state="source_unavailable", observed_count=0))
                store.finish(day, security, "factor", error=factors.get("error") or "BaoStock factor batch unavailable")
                continue
            rows = grouped.get(security, [])
            for number, row in rows:
                record = dict(native=row, source="baostock", source_asset_id=factors["capture_sha256"],
                              source_row=number, observed_at=factors["observed_at"],
                              basis="provider native adjustment factors; no automatic CMES rebasing",
                              historical_available_at=None, compatible_with_cmes_unverified=True)
                digest = hashlib.sha256(canonical(row)).hexdigest()
                inserted = store.db.execute("INSERT OR IGNORE INTO factors VALUES(?,?,?,?,?)",
                                            (day, security, "baostock", digest, canonical(record).decode())).rowcount
                factor_counts["adopted" if inserted else "equal_duplicate"] += 1
                factor_counts["resolved_unused"] -= 1
            # Empty event batches are retained as observations, not fabricated unit factors.
            state = "complete" if rows else "no_factor_event" if date_scoped and security in dated else "source_unsupported" if security.startswith("BJ.") and security not in dated else "empty_unknown"
            store.cover(day, security, "factor", dict(state=state,
                                                      observed_count=len(rows), source="baostock",
                                                      source_asset_id=factors["capture_sha256"],
                                                      event_scope="date-scoped source factor feed only; not absence of corporate actions",
                                                      cmes_basis_bridge="unverified"))
            store.finish(day, security, "factor")
        for kind, batch, counts in (("daily", daily, daily_counts), ("factor", factors, factor_counts)):
            if batch.get("status") == "ok":
                accounting[kind] = dict(source_asset_id=batch["capture_sha256"], **counts,
                                        unused_reason="outside the frozen A-equity scope or already-completed security/day; no replacement")
        # Source-declared daily trading status is separate evidence, not a field filled into another price source.
        for security, native in by_security.items():
            if len(native) != 1:
                continue
            number, row = native[0]
            if row.get("date") != day or row.get("tradestatus") not in {"0", "1"}:
                continue
            current = store.db.execute("SELECT body FROM coverage WHERE day=? AND security=? AND kind='daily'", (day, security)).fetchone()
            if current:
                value = json.loads(current[0])
                value["trading_status_evidence"] = dict(source="baostock", source_asset_id=daily["capture_sha256"],
                                                       source_row=number, tradestatus=row["tradestatus"],
                                                       evidence_status="source_declared")
                store.cover(day, security, "daily", value)
                if row["tradestatus"] == "0" and not value.get("observed_count"):
                    store.finish(day, security, "daily")
    path = store.root / "runs" / day / "baostock-accounting.json"
    if accounting and not path.exists():
        atomic_write(path, canonical(accounting))


def collect_sohu(store, day, http, stopped):
    pending = store.pending(day, "daily")
    for start in range(0, len(pending), 20):
        if stopped():
            break
        jobs = pending[start:start + 20]
        securities = [j["security"] for j in jobs]
        codes = ["cn_" + native_security(s)[3:] for s in securities]
        url = "https://q.stock.sohu.com/hisHq?" + urlencode(dict(
            code=",".join(codes), start=day.replace("-", ""), end=day.replace("-", ""),
            stat="1", order="D", period="d", callback="historySearchHandler", rt="jsonp"))
        try:
            body, receipts = http.get(url, "https://q.stock.sohu.com/")
            match = re.fullmatch(r"\s*historySearchHandler\((.*)\);?\s*", body.decode("gb18030"), re.S)
            if not match:
                raise ValueError("invalid Sohu batch envelope")
            blocks = json.loads(match[1])
            blocks = blocks if isinstance(blocks, list) else [blocks]
            positions = {x.get("code"): n for n, x in enumerate(blocks) if x.get("code") in codes}
            if len(positions) != sum(x.get("code") in codes for x in blocks):
                raise ValueError("duplicate Sohu security blocks")
            receipt = receipts[-1]
            with store.db:
                asset = store.capture(dict(receipt, path=str(http.root / "raw" / (receipt["sha256"] + ".gz"))))
                for security, code in zip(securities, codes):
                    if code not in positions:
                        store.cover(day, security, "daily", dict(state="empty_unknown", observed_count=0,
                                                                 source="sohu", reason="omitted from batch", source_asset_id=asset))
                        store.finish(day, security, "daily")
                        continue
                    try:
                        symbol = native_security(security).replace(".", "").lower()
                        rows, native = sohu_capture(body, receipt, symbol, day, day, source_block=positions[code])
                        if len(rows) > 1 or any(r["date"] != day for r in rows):
                            raise ValueError("Sohu daily key mismatch")
                        counts = Counter()
                        for number, row in enumerate(rows):
                            values = normalize_values({k: str(row[k]) if row.get(k) is not None else None
                                                       for k in ("open", "high", "low", "close", "volume", "amount")})
                            counts.update(store.observe("sohu", "1d", security, day, values, asset,
                                                        positions[code] * 1000 + number, receipt["received_at"]))
                        state = "quality_gap" if counts["conflict"] else "complete" if rows else "empty_unknown"
                        store.cover(day, security, "daily", dict(state=state, observed_count=len(rows), source="sohu",
                                    unit_contract="source rounded lots*100; source 10k CNY*10000; no inferred status",
                                    source_asset_id=asset, source_block=positions[code], input_rows=len(native), **counts))
                        store.finish(day, security, "daily")
                    except (ValueError, RuntimeError, KeyError) as error:
                        store.cover(day, security, "daily", dict(state="quality_gap", observed_count=0, reason=str(error)))
                        store.finish(day, security, "daily", error=str(error))
        except Exception as error:
            with store.db:
                for security in securities:
                    store.cover(day, security, "daily", dict(state="source_unavailable", observed_count=0, reason=str(error), receipts=getattr(error, "receipts", [])))
                    store.finish(day, security, "daily", error=str(error))
            if isinstance(error, SourceBlocked) or "source cooling down" in str(error):
                break
        if start % 200 == 0:
            emit("daily_progress", processed=min(start + 20, len(pending)), scheduled=len(pending))


def _minute_retry_days(store, anchor):
    """A request can recover gaps only in the configured recent-session window."""
    limit = max(1, store.config["minute_window"] // 240)
    return [r[0] for r in store.db.execute(
        "SELECT day FROM calendar WHERE is_open=1 AND day<=? ORDER BY day DESC LIMIT ?",
        (anchor, limit),
    )]


def reopen_minute_gaps(store, day, anchor, *, retry_sources=False):
    """Keep retrying incomplete windows without downloading healthy scopes again."""
    from ashare_data.market.increment_schedule import retry_not_ready

    retry_not_ready(store, day)
    if day not in _minute_retry_days(store, anchor) and day != anchor:
        return
    deadline = time.time() - 3600
    with store.db:
        for row in store.db.execute(
            "SELECT c.security,j.completed_at FROM coverage c JOIN jobs j USING(day,security,kind) "
            "WHERE c.day=? AND c.kind='minute' AND c.state IN "
            "('partial','quality_gap','empty_unknown','source_unavailable') "
            "AND j.state IN ('done','failed')", (day,),
        ).fetchall():
            completed_at = row["completed_at"]
            if retry_sources or not completed_at or datetime.fromisoformat(completed_at).timestamp() <= deadline:
                store.db.execute(
                    "UPDATE jobs SET state='pending',error='refresh_not_ready' "
                    "WHERE day=? AND security=? AND kind='minute'", (day, row["security"]),
                )


def collect_minutes(store, day, http, stopped, *, maximum=None, also_days=()):
    from ashare_data.providers import eastmoney_minute as fallback

    window = store.config["minute_window"]
    statuses, retained, groups, prior = {}, {}, {}, {}
    for target_day in dict.fromkeys([day, *also_days]):
        for security, body in store.db.execute(
            "SELECT security,body FROM coverage WHERE day=? AND kind='daily'", (target_day,)
        ):
            value = json.loads(body)
            statuses[(target_day, security)] = value.get("tradestatus") or value.get(
                "trading_status_evidence", {}
            ).get("tradestatus")
        for security, body in store.db.execute(
            "SELECT security,body FROM coverage WHERE day=? AND kind='minute'", (target_day,)
        ):
            prior[(target_day, security)] = json.loads(body)
        for job in store.pending(target_day, "minute"):
            security = job["security"]
            if job.get("error") != "source_status_recheck":
                groups.setdefault((security, None), []).append(job)
                continue
            groups[(security, target_day)] = [job]
            asset = prior.get((target_day, security), {}).get("source_asset_id")
            symbol = native_security(security).replace(".", "").lower()
            for (body,) in store.db.execute("SELECT body FROM capture_requests WHERE asset_id=?", (asset,)):
                receipt = json.loads(body)
                if parse_qs(urlsplit(receipt.get("url", "")).query).get("symbol") == [symbol] and receipt.get("path"):
                    retained[(security, target_day)] = receipt
                    break
    tasks = list(groups.items())
    if maximum is not None:
        tasks = tasks[:maximum]
    iterator, completed = iter(tasks), 0
    primary_blocked, secondary_blocked = Event(), Event()
    enable_fallback = store.config.get("minute_eastmoney_fallback", True)

    def unavailable(error):
        return isinstance(error, SourceBlocked) or "source cooling down" in str(error)

    def exhausted():
        return primary_blocked.is_set() and (not enable_fallback or secondary_blocked.is_set())

    def has_regular_minutes(coverage):
        expected = coverage.get("expected_regular_labels", 240)
        return expected > coverage.get("missing_regular_labels", expected - coverage.get("observed_count", 0))

    def fetch(key, jobs):
        security, status_day = key
        targets = [j["day"] for j in jobs]
        attempts, details, receipts = {}, {}, []
        if status_day is not None:
            receipt = retained.get(key)
            if receipt is None:
                raise ValueError("retained minute request missing for status-only recheck")
            body = gzip.decompress(Path(receipt["path"]).read_bytes())
            if hashlib.sha256(body).hexdigest() != receipt["sha256"]:
                raise ValueError("retained minute capture changed")
            rows, cov = assess_minutes(body, status_day, window, trade_status=statuses.get((status_day, security)))
            return {status_day: (rows, cov, receipt)}, {}, [receipt]
        refresh = any(j.get("error") == "refresh_not_ready" for j in jobs)
        # Within one close/catch-up pass, all days for a symbol share both requests.
        http.history.refresh = refresh
        try:
            try:
                if primary_blocked.is_set():
                    raise SourceBlocked("Sina minute source paused for this run")
                body, receipt = fetch_minute(http, security, window)
                receipts.append(receipt)
                for d in targets:
                    rows, cov = assess_minutes(body, d, window, trade_status=statuses.get((d, security)))
                    cov["source"] = "sina"
                    attempts[d] = (rows, cov, receipt)
            except Exception as error:
                if unavailable(error):
                    primary_blocked.set()
                for d in targets:
                    details[d] = {"sina": str(error)}
            needed = [
                d for d in targets
                if statuses.get((d, security)) != "0"
                and (d not in attempts or attempts[d][1]["state"] not in {"complete", "suspended"})
                # Do not hammer the earlier windows on which this source usually lacks OHLC.
                and d in fallback_eligible
            ]
            if needed and enable_fallback:
                try:
                    if secondary_blocked.is_set():
                        raise SourceBlocked("Eastmoney minute source paused for this run")
                    body, receipt = fallback.fetch(http, security)
                    receipts.append(receipt)
                    for d in needed:
                        rows, cov = fallback.assess(body, security, d)
                        details.setdefault(d, {})[fallback.SOURCE] = cov["state"]
                        primary = attempts[d][1] if d in attempts else {}
                        previous = prior.get((d, security), {})
                        if cov["state"] == "complete" or (
                            has_regular_minutes(cov)
                            and not has_regular_minutes(primary)
                            and (previous.get("source") != "sina" or not has_regular_minutes(previous))
                        ):
                            if 0 < cov["missing_regular_labels"] < 240:
                                cov["state"] = "partial"
                            attempts[d] = rows, cov, receipt
                except Exception as error:
                    if unavailable(error):
                        secondary_blocked.set()
                    for d in needed:
                        details.setdefault(d, {})[fallback.SOURCE] = str(error)
        finally:
            http.history.refresh = False
        return attempts, details, receipts

    fallback_eligible = set(_minute_retry_days(store, day)[:fallback.WINDOW]) | {day}
    workers = store.config.get("minute_workers", 2)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        active = {}
        while active or not stopped():
            while len(active) < workers and not stopped() and not exhausted():
                task = next(iterator, None)
                if task is None:
                    break
                key, jobs = task
                for job in jobs:
                    store.start(job["day"], key[0], "minute")
                active[pool.submit(fetch, key, jobs)] = task
            if not active:
                break
            done, _ = wait(active, timeout=1, return_when=FIRST_COMPLETED)
            for future in done:
                (security, _), jobs = active.pop(future)
                try:
                    attempted, details, receipts = future.result()
                except Exception as error:
                    attempted, details, receipts = {}, {j["day"]: {"sina": str(error)} for j in jobs}, []
                with store.db:
                    for receipt in receipts:
                        store.capture(dict(receipt, path=receipt.get("path") or str(
                            http.root / "raw" / (receipt["sha256"] + ".gz")
                        )))
                    for target_day in (j["day"] for j in jobs):
                        previous = prior.get((target_day, security))
                        current = attempted.get(target_day)
                        if current is None:
                            coverage = dict(state="source_unavailable", observed_count=0)
                            if statuses.get((target_day, security)) == "0":
                                coverage.update(state="suspended", expected_regular_labels=0, missing_regular_labels=0)
                        else:
                            rows, coverage, receipt = current
                            source = coverage.get("source", "sina")
                            asset = receipt["sha256"]
                            changes = Counter()
                            for row in rows:
                                if row["disposition"] == "adopted":
                                    changes.update(store.observe(source, "1m", security, target_day, row, asset,
                                                                 row["source_row"], receipt["received_at"]))
                                elif row["disposition"] in {"quarantined", "format_rejected"}:
                                    store.rejected(target_day, security, "minute", asset, row)
                            if changes["conflict"]:
                                coverage["state"] = "quality_gap"
                            coverage.update(source_asset_id=asset, normalization_changes=dict(changes))
                        failed_attempt = coverage["state"] == "source_unavailable"
                        if previous and coverage["state"] not in {"complete", "suspended", "window_expired"}:
                            if (previous.get("observed_count", 0) > coverage.get("observed_count", 0)
                                    or (previous.get("source") == fallback.SOURCE and has_regular_minutes(previous)
                                        and coverage.get("source") != fallback.SOURCE)):
                                coverage = dict(previous)
                        if target_day in details:
                            coverage["source_attempts"] = details[target_day]
                        store.cover(target_day, security, "minute", coverage)
                        store.finish(target_day, security, "minute", error=(
                            "minute source unavailable" if failed_attempt else None
                        ))
                completed += 1
                if completed % 25 == 0 or not active:
                    emit("minute_progress", completed=completed, scheduled=len(tasks), security=security)
                if completed % 100 == 0:
                    store.report(day)
                    store.budget()
    if exhausted():
        store.minute_sources_blocked = True
        with store.db:
            store.event("minute_sources_blocked", dict(day=day, attempted=completed, scheduled=len(tasks)))
    return completed


def run(root, day, *, phase="all", max_minute_jobs=None, retry_sources=False, capture_day=None, also_minute_days=()):
    store = IncrementStore(root)
    directory = store.root / "runs" / day
    directory.mkdir(parents=True, exist_ok=True)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    if date.fromisoformat(day) > today:
        raise ValueError("future trading date")
    state = {"stop": False}
    def stopped():
        return state["stop"] or stopped.blocked or (store.root / "STOP").exists()
    stopped.blocked = False
    def halt(*args):
        state["stop"] = True
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    for sig in handlers:
        signal.signal(sig, halt)
    started = time.monotonic()
    try:
        with store.writer():
            store.register_request_cache(capture_day or day)
            atomic_write(directory / "process.json", canonical(dict(pid=__import__('os').getpid(), started_at=utc_now(), day=day, phase=phase)))
            store.budget()
            http = IncrementHTTP(store.root / "runs" / (capture_day or day) / "http", store.root,
                                 interval=store.config["interval"], timeout=20)
            from ashare_data.market.increment_schedule import retry_not_ready
            if phase == "close":
                from ashare_data.market.increment_schedule import load_base_calendar

                base = load_base_calendar(store)
                known = store.db.execute("SELECT is_open FROM calendar WHERE day=?", (day,)).fetchone()
                if known and not known[0]:
                    return dict(trade_date=day, stopped=False, skipped="market_closed")
                prepare_close_scope(store, day, http, base)
                also_minute_days = _minute_retry_days(store, day)
            elif phase == "benchmark":
                from ashare_data.market.benchmarks import collect_benchmarks
                from ashare_data.market.increment_schedule import load_base_calendar, calendar_from_batches

                if not store.db.execute("SELECT 1 FROM calendar WHERE day=?", (day,)).fetchone():
                    load_base_calendar(store)
                if not store.db.execute("SELECT 1 FROM calendar WHERE day=?", (day,)).fetchone():
                    calendar_from_batches(store, bao_batches(store, day, retry=retry_sources))
                store.seed([])
                collect_benchmarks(store, day, http, stopped=stopped)
            elif phase in {"all", "prepare"}:
                prepare(store, day, http, retry_sources=retry_sources)
                if not stopped() and store.config.get("benchmark_securities"):
                    from ashare_data.market.benchmarks import collect_benchmarks

                    collect_benchmarks(store, day, http, stopped=stopped)
                if not stopped() and "sohu" in store.config["daily_sources"]:
                    collect_sohu(store, day, http, stopped)
            retry_not_ready(store, day)
            if phase in {"all", "minute", "close"} and not stopped():
                retry_anchor = capture_day or day
                for target_day in dict.fromkeys([day, *also_minute_days]):
                    reopen_minute_gaps(store, target_day, retry_anchor, retry_sources=retry_sources)
                if not store.db.execute("SELECT 1 FROM scopes WHERE day=?", (day,)).fetchone():
                    raise ValueError("prepare the all-market scope first")
                collect_minutes(store, day, http, stopped, maximum=max_minute_jobs, also_days=also_minute_days)
            with store.db:
                store.event("run_finished", dict(day=day, phase=phase, elapsed_seconds=time.monotonic() - started, stopped=stopped()))
            result = store.report(day)
            result.update(elapsed_seconds=time.monotonic() - started, stopped=stopped(),
                          minute_sources_blocked=getattr(store, "minute_sources_blocked", False))
            emit("run_finished", **result)
            return result
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        store.close()
