"""Inspect and explicitly append offline CMES bar packages to a formal release."""

from collections import Counter
from contextlib import closing
from datetime import date
from decimal import Decimal
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

from ashare_data.core.model import require
from ashare_data.providers import cmes
from ashare_data.providers.daily_sources import session_labels
from ashare_data.storage.daily_increment import IncrementStore, initialize
from ashare_data.storage.increment_release import _norm_bar_key, publish_increment
from ashare_data.storage.market_release import FIELDS, MarketRelease, canonical, connection

SCHEMA = "ad-offline-bar-dropbox.v1"
PROFILES = {
    key for key, profile in cmes.BAR_PROFILES.items()
    if profile.get("asset_class", "equity") == "equity"
}
STANDARD_FOLDERS = {
    "split_daily": "daily-lots-kcny",
    "new_stock_minutes": "minute-shares-cny",
    "a_stock_1min": "minute-shares-cny",
}


def _day(value):
    parsed = date.fromisoformat(value).isoformat()
    require(parsed == value, "OFFLINE_DATE", "Expected YYYY-MM-DD")
    return parsed


def _delivery(inbox, release):
    path = Path(inbox).expanduser().resolve(strict=True)
    require(path.is_dir(), "OFFLINE_INPUT", "Select a dropbox directory")
    inputs, ignored, profiles_by_content = [], [], {}
    for child in sorted(path.rglob("*")):
        relative = child.relative_to(path)
        if any(p.startswith(".") for p in relative.parts) or not child.is_file():
            continue
        family = relative.parts[0] if len(relative.parts) > 1 else None
        if family == "packages" and len(relative.parts) >= 3:
            family = relative.parts[1]
        profile = STANDARD_FOLDERS.get(family, family)
        if (
            child.suffix.lower() not in {".csv", ".zip"}
            or profile not in PROFILES
            or not child.resolve().is_relative_to(path)
        ):
            ignored.append(str(relative))
            continue
        info = child.stat()
        asset = cmes.source_asset(child, kind="bars", profile=profile)
        if family in STANDARD_FOLDERS and profile.startswith("minute-"):
            from ashare_data.market.daily_increment import _resolve_cmes_minute_profile

            asset["profile"] = profile = _resolve_cmes_minute_profile(asset["sha256"], release, profile)
        assigned = profiles_by_content.setdefault(asset["sha256"], profile)
        require(profile == assigned, "OFFLINE_PROFILE", "Identical bytes have conflicting unit profiles")
        inputs.append((child, info, asset))
    require(inputs, "OFFLINE_INPUT", "Put ZIP or CSV packages in a supported profile directory",
            {"profiles": sorted(PROFILES), "ignored": ignored})
    return path, inputs, ignored


def _fingerprint(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _values(row):
    return tuple(None if row.get(k) is None else Decimal(str(row[k])) for k in FIELDS)


def _load(store, release, imports, encoding, start, end, securities):
    counts = Counter()
    candidate_dates, package_stats = set(), []
    store.seed([])
    with store.db:
        store.db.execute("CREATE TABLE offline_source_rows(row_id INTEGER PRIMARY KEY, member TEXT)")
        for path, before, asset in imports:
            require(_fingerprint(before) == _fingerprint(path.stat()),
                    "OFFLINE_INPUT_CHANGED", "Input changed during preview: " + path.name)
            asset_id = store.capture(asset)
            profile = asset["profile"]
            frequency = "1m" if profile.startswith("minute-") else "1d"
            kind = "minute" if frequency == "1m" else "daily"
            package_dates, package_count = set(), 0
            planned = set()
            for row in cmes.bar_rows(path, profile=profile, encoding=encoding, securities=securities):
                d = row.get("trade_date")
                if d and ((start and d < start) or (end and d > end)):
                    continue
                counts["input_rows"] += 1
                package_count += 1
                security = row["security"]
                if d:
                    candidate_dates.add(d)
                    package_dates.add(d)
                known = release.instruments.get(security, {})
                if row["disposition"] != "adopted" or known.get("asset_class") != "equity":
                    counts["invalid_rows"] += 1
                    continue
                status = store.observe("cmes", frequency, security, d, row, asset_id, row["source_row"],
                                       asset["observed_at"])
                counts["equal_package_rows"] += status["duplicate"]
                if status["added"]:
                    store.db.execute("INSERT INTO offline_source_rows VALUES(last_insert_rowid(),?)",
                                     (row["source_member"],))
                planned.add((d, security))
            store.db.executemany("INSERT OR IGNORE INTO scopes VALUES(?,?,'expected','cmes_offline')", planned)
            store.db.executemany("INSERT OR IGNORE INTO jobs(day,security,kind,state) VALUES(?,?,?,'done')",
                                 ((d, security, kind) for d, security in planned))
            require(_fingerprint(before) == _fingerprint(path.stat()),
                    "OFFLINE_INPUT_CHANGED", "Input changed during preview: " + path.name)
            package_stats.append(dict(path=path, profile=profile, sha256=asset["sha256"],
                                      input_rows=package_count,
                                      first_date=min(package_dates, default=None),
                                      last_date=max(package_dates, default=None)))
    return counts, candidate_dates, package_stats


def _iso_bounds(frequency, start, end):
    if frequency == "1d":
        return start, end
    return start + "T00:00:00+08:00", end + "T23:59:59+08:00"


def _preview_groups(store, release, counts, start, end, reader):
    gaps = []
    coverage = []
    groups = store.db.execute(
        "SELECT frequency,security,min(trade_date),max(trade_date) FROM observations "
        "GROUP BY frequency,security ORDER BY frequency,security"
    ).fetchall()
    pending = set()
    calendar_days = set()
    with release.metadata() as db:
        if (start or end) and db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='calendar'"
        ).fetchone():
            calendar_days = {r[0] for r in db.execute(
                "SELECT date FROM calendar WHERE date BETWEEN ? AND ?",
                (start or min((row[2] for row in groups), default="9999-12-31"),
                 end or max((row[3] for row in groups), default="0001-01-01")),
            )}
    with store.db:
        for frequency, security, first, last in groups:
            table, expected_series = ("bars_1d", 1) if frequency == "1d" else ("bars_1m", 7)
            official = (
                release.read(table, security, *_iso_bounds(frequency, start or first, end or last), reader=reader)
                if security in release.identifiers else []
            )
            by_day = {}
            for row in official:
                day = str(row["trade_date"])[:10]
                by_day.setdefault(day, {}).setdefault(
                    _norm_bar_key(frequency, row.get("label_at")), []).append(row)
            current_gaps = 0
            available = 0
            new_rows = 0
            package_days = {
                r[0] for r in store.db.execute(
                    "SELECT DISTINCT trade_date FROM observations WHERE frequency=? AND security=? ORDER BY trade_date",
                    (frequency, security),
                )
            }
            checked_days = package_days | {
                d for d in calendar_days if (start or first) <= d <= (end or last)
            }
            for day in sorted(checked_days):
                old = by_day.get(day, {})
                # Keep known suspended days out of an asserted minute shortfall.
                if frequency == "1m" and day not in package_days and security in release.identifiers:
                    daily = release.read("bars_1d", security, day, day, reader=reader)
                    if daily and str(daily[0].get("tradestatus")) == "0":
                        continue
                after = set(old)
                alternate = any(x["series_id"] != expected_series for by_key in old.values() for x in by_key)
                records = store.db.execute(
                    "SELECT rowid,* FROM observations WHERE frequency=? AND security=? AND trade_date=? "
                    "ORDER BY label_at,row_hash", (frequency, security, day)
                ).fetchall()
                incoming = {}
                for row in records:
                    incoming.setdefault(_norm_bar_key(frequency, row["label_at"]), []).append(dict(row))
                if frequency == "1m" and alternate:
                    regular = {_norm_bar_key("1m", t + "+08:00") for t in session_labels(day)}
                    # Replace regular bars as a single source/day. Never splice CMES into Sina,
                    # replace a complete day, or throw away the sole usable bar for a label.
                    if (regular - old.keys() and set(incoming) == regular
                            and all(len(r) == 1 for r in incoming.values())
                            and {r["series_id"] for group in old.values() for r in group} == {6}):
                        counts["replaced_partial_sina_days"] += 1
                        counts["superseded_sina_rows"] += len(old)
                        alternate = False
                        existing = {}
                    else:
                        existing = old
                else:
                    existing = old
                for label, rows in incoming.items():
                    reason = None
                    if len(rows) != 1:
                        reason = "package_conflict_rows"
                    elif label in existing:
                        reason = ("existing_equal_rows" if any(_values(rows[0]) == _values(x)
                                                               for x in existing[label])
                                  else "existing_conflict_rows")
                    elif alternate:
                        reason = "alternate_series_rows"
                    if reason:
                        counts[reason] += len(rows)
                        store.db.executemany("DELETE FROM observations WHERE rowid=?",
                                             [(r["rowid"],) for r in rows])
                        continue
                    counts["would_add_rows"] += 1
                    new_rows += 1
                    pending.add(day)
                    after.add(label)
                if frequency == "1m":
                    labels = {_norm_bar_key("1m", t + "+08:00") for t in session_labels(day)}
                    before_gaps, after_gaps = len(labels - old.keys()), len(labels - after)
                    current_gaps += before_gaps
                    available += len(labels & after)
                    if after_gaps:
                        item = {"security": security, "trade_date": day,
                                "missing_regular_minutes_before": before_gaps,
                                "missing_regular_minutes_after": after_gaps}
                        if day not in package_days:
                            item["no_package_rows"] = True
                        gaps.append(item)
                else:
                    current_gaps += int(not old)
                    available += int(bool(after))
                    if not after:
                        gaps.append({"security": security, "trade_date": day, "missing_daily": True,
                                     "no_package_rows": day not in package_days})
            coverage.append(dict(table=table, security=security, first_date=first, last_date=last,
                                 package_days=len(package_days), checked_days=len(checked_days),
                                 covered_units_after=available,
                                 missing_units_before=current_gaps, would_add_rows=new_rows))
    return coverage, gaps, sorted(pending)


def offline_dropbox(release_root, inbox, *, start=None, end=None, securities=None,
                    encoding="utf-8-sig", confirmed_import=None, expected_parent=None,
                    free_reserve_bytes=0):
    """Preview against one formal release; publish only the confirmed archive identity and parent."""
    if start:
        start = _day(start)
    if end:
        end = _day(end)
    require(not start or not end or start <= end, "OFFLINE_DATE", "Start must not follow end")
    securities = sorted({cmes.normalize_security(s) for s in securities}) if securities else None
    release = MarketRelease(release_root)
    inbox, imports, ignored = _delivery(inbox, release)
    requested = dict(schema=SCHEMA, encoding=encoding, start=start, end=end, securities=securities,
                     inputs=sorted({(asset["profile"], asset["sha256"])
                                    for _, _, asset in imports}))
    import_id = hashlib.sha256(canonical(requested)).hexdigest()
    if confirmed_import is not None:
        require(confirmed_import == import_id, "OFFLINE_INPUT_CHANGED",
                "Package contents or scope changed; preview again")
        if import_id in release.manifest.get("offline_bar_imports", {}):
            return dict(release=release.receipt(), unchanged=True, already_applied=True,
                        import_id=import_id, added_rows=0)
        require(expected_parent == release.sha256, "MARKET_PARENT_CHANGED",
                "Formal release advanced; preview the offline input again")
    with TemporaryDirectory(prefix="ashare-offline-") as workspace:
        initialize(workspace, dict(
            base_release={"root": str(release.root), "release_id": release.release_id,
                          "manifest_sha256": release.sha256},
            daily_sources=["baostock", "sohu"], free_reserve_bytes=free_reserve_bytes,
        ))
        with closing(IncrementStore(workspace)) as store:
            counts, dates, packages = _load(store, release, imports, encoding, start, end, securities)
            for package in packages:
                package["path"] = str(package["path"].relative_to(inbox))
            with closing(connection(memory="256MB", threads=2)) as reader:
                coverage, gaps, days = _preview_groups(store, release, counts, start, end, reader)
        preview = dict(release=release.receipt(), import_id=import_id, scope=requested,
                       ignored_paths=ignored, packages=packages, counts=dict(counts), coverage=coverage,
                       gaps=gaps, input_first_date=min(dates, default=None),
                       input_last_date=max(dates, default=None), preview_only=confirmed_import is None,
                       publication_blocked=("layered_metadata_parent"
                                            if release.manifest.get("daily_metadata_delta") else None))
        if confirmed_import is None:
            return preview
        if not days:
            return dict(preview, unchanged=True, added_rows=0)
        require(not release.manifest.get("daily_metadata_delta"), "OFFLINE_DELTA_PARENT",
                "This parent uses layered market metadata; use a layer-aware publisher")
        published = publish_increment(
            workspace, days=days, release_root=release.root, expected_parent_sha256=expected_parent,
            offline_import=import_id, free_reserve_bytes=free_reserve_bytes,
        )
        return dict(preview, publication=published, added_rows=published["added_rows"],
                    unchanged=published["unchanged"])
