"""Read-only collection monitor, with formal watermarks independent of staging receipts."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta
import fcntl
import json
from pathlib import Path
import re
import sqlite3
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

import duckdb

from ashare_data.core.model import DataError
from ashare_data.storage.daily_increment import COMPLETE_COVERAGE
from ashare_data.storage.market_release import MarketRelease, atomic_write, canonical, connection

SCHEMA = "ad-collection-status.v1"
CHINA = ZoneInfo("Asia/Shanghai")
FREQUENCIES = {"session", "daily", "weekly", "monthly", "event"}
ALERT_TEXT = {
    "lagging": "正式库更新滞后", "partial": "正式库覆盖有缺口", "failed": "运行失败",
    "not_run": "未见当期运行", "unavailable": "状态不可用", "incomplete": "当期采集未完成",
    "calendar_unknown": "交易日历未覆盖目标日期",
}


def read(path):
    return json.loads(Path(path).expanduser().read_bytes())


def save(path, body):
    atomic_write(Path(path).expanduser(), canonical(body))


def iso_date(value):
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def instant(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def calendar(release):
    """Read open sessions and explicitly verified closures from the formal release."""
    days = {}
    with release.metadata() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "cmes_calendar" in tables:
            for day, is_open in db.execute(
                "SELECT trade_date,min(is_open) FROM cmes_calendar "
                "WHERE venue IN ('XSHG','XSHE') GROUP BY trade_date "
                "HAVING count(DISTINCT venue)=2 AND min(is_open)=max(is_open)"
            ):
                days[day] = is_open
        if "calendar" in tables:
            for (day,) in db.execute("SELECT date FROM calendar"):
                days[day] = 1
    return {day: bool(value) for raw, value in days.items() if (day := iso_date(raw))}


def collector_calendar(path, now):
    """An optional scheduler control DB helps distinguish closures from staleness.

    These verified calendar flags are used for expectations only, never to
    advance the displayed formal watermarks.
    """
    if not path:
        return {}
    path = Path(path).expanduser().absolute()
    anchor = now.astimezone(CHINA).date()
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute("SELECT day,is_open FROM calendar WHERE day BETWEEN ? AND ?",
                              ((anchor - timedelta(days=35)).isoformat(), anchor.isoformat()))
            return {day: bool(value) for day, value in rows}
    except (OSError, sqlite3.Error):
        return {}


def date_column_watermark(release, items, column, kinds=()):
    if not re.fullmatch(r"[a-z_][a-z_0-9]*", column):
        raise ValueError("Unexpected watermark date column")
    paths = sorted({str(release.verify(item)) for item in items})
    if not paths:
        return None
    day = ("CAST(timezone('Asia/Shanghai', try_cast(observed_at AS TIMESTAMPTZ)) AS DATE)"
           if column == "observed_at" else "try_cast(substr(cast(" + column + " AS VARCHAR),1,10) AS DATE)")
    with closing(connection(threads=2)) as db:
        (value,) = db.execute(
            "SELECT max(" + day + ") FROM read_parquet(?, union_by_name=true)"
            + (" WHERE kind IN (SELECT unnest(?))" if kinds else ""),
            [paths, kinds] if kinds else [paths],
        ).fetchone()
    return value.isoformat() if value else None


def formal_summary(release, feeds):
    """Summarize committed files and release-scoped gap diagnostics, not live staging."""
    by_table = defaultdict(list)
    for item in [*release.files, *release.manifest.get("evidence", [])]:
        if item.get("table"):
            by_table[item["table"]].append(item)
    indexes = {
        item["instrument_id"]
        for item in release.instruments.values()
        if item.get("asset_class") == "index"
    }
    results = {}
    membership = release.manifest.get("membership_snapshots", [])
    membership_days = defaultdict(lambda: defaultdict(dict))
    for item in membership:
        if item.get("historical") or not (stamp := instant(item.get("observed_at"))):
            continue
        kind, group = item.get("kind"), item.get("group")
        day_groups = membership_days[kind][stamp.astimezone(CHINA).date().isoformat()]
        prior = day_groups.get(group)
        if prior is None or (item["status"] == "received", stamp) > (prior[1] == "received", prior[0]):
            day_groups[group] = (stamp, item["status"])
    facts = release.manifest.get("scheduled_facts", {}).get("layers", [])
    for feed in feeds:
        tables = feed.get("tables", [])
        selector = feed.get("asset_class")
        latest = None
        requested = sorted(set(feed.get("securities", [])))
        per_security = dict.fromkeys(requested)
        series = {release.identifiers[key]: key for key in requested if key in release.identifiers}
        for table in tables:
            for item in by_table[table]:
                instrument = item.get("instrument_id")
                if requested and instrument not in series:
                    continue
                if selector == "index" and instrument not in indexes:
                    continue
                if selector == "equity" and instrument in indexes:
                    continue
                if day := iso_date(item.get("last_date")):
                    latest = max(latest or day, day)
                    if requested:
                        key = series[instrument]
                        per_security[key] = max(per_security[key] or day, day)
        date_error = False
        member_coverage = defaultdict(dict)
        try:
            for table, column in feed.get("date_columns", {}).items():
                if day := date_column_watermark(release, by_table[table], column):
                    latest = max(latest or day, day)
            if kind := feed.get("scheduled_fact_kind"):
                objects = [entry["object"] for entry in facts if kind in entry["kinds"]]
                column = feed.get("scheduled_fact_date", "observed_at")
                if day := date_column_watermark(release, objects, column, [kind]):
                    latest = max(latest or day, day)
            if kind := feed.get("membership_kind"):
                groups = set(feed.get("membership_groups", []))
                records = membership_days[kind]
                for day, recorded in records.items():
                    day_groups = {group: status for group, (_, status) in recorded.items()
                                  if not groups or group in groups}
                    if any(status == "received" for status in day_groups.values()):
                        latest = max(latest or day, day)
                    seen = set(day_groups)
                    missing = sum(state != "received" for state in day_groups.values())
                    member_coverage[day] = {"expected": len(groups) if groups else len(seen),
                                            "missing": missing + len(groups - seen)}
                if groups:
                    member_coverage["default"] = {"expected": len(groups), "missing": len(groups)}
        except (OSError, DataError, duckdb.Error):
            date_error = True
        results[feed["id"]] = {"latest": latest, "securities": per_security,
                               "date_error": date_error, "membership": member_coverage}
    repairs = defaultdict(lambda: defaultdict(set))
    updates = release.manifest.get("free_daily_updates", {})
    for imported in release.manifest.get("offline_bar_imports", {}).values():
        for repair in imported.get("repaired_gaps", []):
            day, kind, security = (repair.get(field) for field in ("day", "kind", "security"))
            if updates.get(day) and updates[day] == repair.get("collection_digest") and kind and security:
                repairs[day][kind].add(security)
    days = calendar(release)
    return {
        "release": {"id": release.release_id, "sha256": release.sha256},
        "metadata": str(release.metadata_path.relative_to(release.root)),
        "watermarks": results,
        "latest_summary": release.manifest.get("free_daily_coverage", {}),
        "repaired_scopes": {day: {kind: len(scopes) for kind, scopes in kinds.items()}
                            for day, kinds in repairs.items()},
        "sessions": sorted(day for day, opened in days.items() if opened),
        "closed": sorted(day for day, opened in days.items() if not opened),
    }


def load_formal(root, feeds, cache_path):
    root = Path(root).expanduser().resolve()
    pointer = read(root / "CURRENT.json")
    key = {"id": pointer["release_id"], "sha256": pointer["sha256"]}
    # Mini's manifest can exceed 1 GB; the normal run reads only CURRENT and the
    # cached summary. Recompute after publication or a change to monitored feeds.
    try:
        cache = read(cache_path)
        saved = cache["formal"]
        if cache.get("revision") == 2 and cache["feeds"] == feeds and saved["release"] == key:
            (root / saved["metadata"]).stat()
            return saved
    except (OSError, ValueError, KeyError):
        pass
    release = MarketRelease(root, key["id"], expected_manifest_sha256=key["sha256"])
    result = formal_summary(release, feeds)
    save(cache_path, {"formal": result, "feeds": feeds, "revision": 2})
    return result


def expected_day(now, feed, formal):
    today = now.date()
    cutoff = time.fromisoformat(feed.get("due", "22:30"))
    deadline = today if now.time() >= cutoff else today - timedelta(days=1)
    cadence = feed["frequency"]
    if cadence == "session":
        day = deadline.isoformat()
        if formal is None:
            return None
        opened, closed = set(formal["sessions"]), set(formal.get("closed", []))
        # Use confirmed session or closure flags. A gap in a session-only
        # calendar is not evidence that the exchange was closed.
        for _ in range(35):
            day = deadline.isoformat()
            if day in opened:
                return day
            if day not in closed and deadline.weekday() < 5:
                return None
            deadline -= timedelta(days=1)
        return None
    if cadence == "weekly":
        weekday = int(feed.get("weekday", 0))
        return (deadline - timedelta(days=(deadline.weekday() - weekday) % 7)).isoformat()
    if cadence == "monthly":
        first = deadline.replace(day=1)
        # Day-of-month would be ambiguous on shortened months; weekly or first day is enough.
        return first.isoformat()
    return deadline.isoformat()


def job_active(path):
    try:
        with Path(path).expanduser().open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass
    return False


def facts_run(path):
    result = read(path)
    when = datetime.fromtimestamp(Path(path).stat().st_mtime, CHINA)
    errors = result.get("error_count", int(result.get("disclosure_discovery", {}).get("state") == "error"))
    pending = sum(result.get("pending", {}).values())
    limitations = sum(result.get("provider_limitations", {}).values())
    return {"actual_run_at": result.get("actual_run_at") or when.isoformat(),
            "report_day": result.get("date"),
            "status": "failed" if errors else "deferred" if pending else "succeeded",
            "health": {"incomplete_count": pending, "errored_count": errors,
                       "provider_limited_count": limitations}}


def load_jobs(sources, now=None):
    jobs = {}
    for key, config in sources.items():
        if isinstance(config, str):
            config = {"report": config}
        try:
            if config.get("format") == "dated_facts":
                today = (now or datetime.now(CHINA)).astimezone(CHINA).date()
                # Search newest dated receipt without scanning thousands of raw captures.
                job = next((facts_run(path) for i in range(14)
                            if (path := Path(config["report"].format(
                                day=(today - timedelta(days=i)).isoformat()
                            )).expanduser()).is_file()), None)
            else:
                job = read(config["report"])
        except (OSError, ValueError):
            job = None
        if config.get("lock") and job_active(config["lock"]):
            job = dict(job or {}, active=True)
        if job and job.get("status") == "running" and not job.get("active"):
            when = instant(job.get("actual_run_at"))
            age = (now or datetime.now(CHINA)) - when if when else None
            if age is None or age > timedelta(seconds=config.get("run_timeout_seconds", 21600)):
                job = dict(job, status="failed")
        jobs[key] = job
    return jobs


def run_view(job, item_name, day, now):
    if not isinstance(job, dict):
        return {"state": "unavailable", "at": None}
    at = instant(job.get("actual_run_at"))
    state = "unavailable"
    if job.get("active") or job.get("status") == "running":
        state = "running"
    elif at and at.astimezone(CHINA) <= now:
        report_day = iso_date(job.get("report_day")) or at.astimezone(CHINA).date().isoformat()
        item = (job.get("items") or {}).get(item_name, {}) if item_name else {}
        item_day = item.get("day") or ""
        health = job.get("health") or {}
        if day is not None and (report_day < day or item_name and item_day < day):
            state = "not_run"
        elif job.get("status") in {"failed", "interrupted"} or item.get("error") or (
            job.get("reason") in {"low_free_disk", "stop_requested"}
        ) or (not item_name and health.get("errored_count")):
            state = "failed"
        elif job.get("status") == "deferred" or (item_name and not item.get("complete")) or (
            not item_name and (health.get("incomplete_count") or health.get("dependency_blocked_count"))
        ):
            state = "incomplete"
        else:
            state = "complete"
    return {"state": state, "at": at.isoformat() if at else None}


def unresolved(formal, feed, expected):
    """Count unresolved security scopes only when authoritative expected coverage exists."""
    if not (formal and expected):
        return None, None
    watermark = formal["watermarks"][feed["id"]]
    per_security = watermark["securities"]
    membership = watermark.get("membership", {})
    if evidence := membership.get(expected, membership.get("default")):
        return evidence["expected"], evidence["missing"]
    coverage = formal["latest_summary"].get(expected, {})
    by_kind = coverage.get("kinds", {}).get(feed.get("coverage_kind"), {})
    repaired = formal.get("repaired_scopes", {}).get(expected, {}).get(feed.get("coverage_kind"), 0)
    if type(by_kind.get("expected")) is int and type(by_kind.get("missing")) is int:
        return by_kind["expected"], max(0, by_kind["missing"] - repaired)
    if per_security:
        # Descriptor end dates can prove a missing latest session but cannot
        # certify holes in earlier ranges.
        if any(value and value > expected for value in per_security.values()):
            return None, None
        return len(per_security), sum((day or "") < expected for day in per_security.values())
    states = by_kind.get("states")
    scope_count = coverage.get("scope_count")
    if not isinstance(states, dict) or type(scope_count) is not int or scope_count <= 0:
        return None, None
    classified = sum(states.values())
    if classified > scope_count:
        return None, None
    not_due = states.get("suspended", 0) + states.get("not_applicable", 0)
    if feed.get("coverage_kind") == "factor":
        not_due += states.get("no_factor_event", 0)
    return scope_count - not_due, max(0, scope_count - repaired - sum(
        count for state, count in states.items() if state in COMPLETE_COVERAGE
    ))


def evaluate(config, formal, jobs, now, *, storage_error=False):
    now = now.astimezone(CHINA)
    alerts = {}
    if storage_error:
        alerts["formal:unavailable"] = "正式库不可读（检查外置盘和发布清单）"
    rows = []
    for feed in config["feeds"]:
        key = feed["id"]
        when = expected_day(now, feed, formal)
        watermark = formal["watermarks"][key] if formal else {}
        latest = watermark.get("latest")
        event = feed["frequency"] == "event"
        run = run_view(jobs.get(feed.get("job")), feed.get("item"), when, now)
        due_scopes, missing = unresolved(formal, feed, when)
        if storage_error or watermark.get("date_error"):
            state = "unavailable"
        elif feed["frequency"] == "session" and when is None:
            state = "calendar_unknown"
        elif latest is not None and when is not None and latest >= when and missing and not event:
            state = "partial"
        elif not event and when is not None and (latest is None or latest < when):
            # Events are judged by completed checks, not a required new value.
            state = "lagging"
        elif feed.get("job") and run["state"] in {
            "failed", "not_run", "unavailable", "incomplete", "running",
        }:
            state = run["state"]
        elif event:
            state = "checked" if run["state"] == "complete" else "unverified"
        else:
            state = "current"
        row = {
            "id": key, "label": feed["label"], "frequency": feed["frequency"],
            "official_date": latest, "expected_date": None if event else when,
            "expected_scopes": due_scopes, "unresolved_scopes": missing,
            "status": state,
            "last_run_at": run["at"],
            "last_run_status": run["state"] if feed.get("job") else None,
        }
        rows.append(row)
        if not storage_error and state in ALERT_TEXT:
            alerts[key + ":" + state] = f"{feed['label']}：{ALERT_TEXT[state]}"
    jobs_view = []
    for key in config.get("jobs", {}):
        job = jobs[key]
        view = run_view(job, None, None, now)
        health = (job or {}).get("health", {})
        job_config = config["jobs"][key]
        label = job_config.get("label", key) if isinstance(job_config, dict) else key
        if view["state"] == "failed" and not any(
            feed.get("job") == key and rows[i]["status"] == "failed"
            for i, feed in enumerate(config["feeds"])
        ):
            alerts["job:" + key + ":failed"] = f"{label}：运行失败"
        jobs_view.append({
            "id": key, "label": label, **view,
            "completed": health.get("complete_count"),
            "errors": health.get("errored_count"),
            "incomplete": health.get("incomplete_count"),
            "provider_limitations": health.get("provider_limited_count"),
        })
    return {
        "schema": SCHEMA, "generated_at": now.isoformat(),
        "fresh_until": (now + timedelta(seconds=config.get("fresh_seconds", 900))).isoformat(),
        "formal_release": formal["release"] if formal else None,
        "data": rows, "jobs": jobs_view, "alerts": alerts,
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post(url, payload=None):
    data = b"" if payload is None else canonical(payload)
    request = Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with build_opener(NoRedirect).open(request, timeout=5):
        pass


def monitor(config, *, report_path, now=None, alert_url=None, heartbeat_url=None, send=post):
    now = now or datetime.now(CHINA)
    report_path = Path(report_path).expanduser().resolve()
    cache_path = report_path.with_suffix(".formal-cache.json")
    alert_path = report_path.with_suffix(".last-delivered-alerts.json")
    try:
        formal = load_formal(config["release_root"], config["feeds"], cache_path)
        verified = collector_calendar(config.get("calendar_db"), now)
        # Existing formal observations retain precedence over the scheduler cache.
        days = dict(verified)
        days.update({day: False for day in formal.get("closed", [])})
        days.update({day: True for day in formal["sessions"]})
        formal = {
            **formal, "sessions": [day for day, opened in days.items() if opened],
            "closed": [day for day, opened in days.items() if not opened],
        }
        storage_error = False
    except (OSError, ValueError, KeyError, RuntimeError, DataError, sqlite3.Error):
        formal, storage_error = None, True
    result = evaluate(config, formal, load_jobs(config.get("jobs", {}), now), now, storage_error=storage_error)
    save(report_path, result)
    failures = []
    if alert_url:
        try:
            previous = read(alert_path)
        except (OSError, ValueError):
            previous = {}
        current = result["alerts"]
        if storage_error:
            # A dropped disk hides earlier feed findings; it doesn't resolve them.
            current = {**{key: value for key, value in previous.items()
                          if not key.startswith(("formal:", "job:"))}, **current}
        # A retry running in the background is not evidence that its earlier failure resolved.
        running = {x["id"] for x in result["data"] if x["last_run_status"] == "running"}
        active_jobs = {"job:" + x["id"] + ":failed" for x in result["jobs"] if x["state"] == "running"}
        current = {**{key: value for key, value in previous.items()
                      if key in active_jobs or key.rpartition(":")[0] in running}, **current}
        opened = {key: text for key, text in current.items() if key not in previous}
        recovered = {key: text for key, text in previous.items() if key not in current}
        if opened or recovered:
            try:
                send(alert_url, {"opened": opened, "recovered": recovered})
                save(alert_path, current)
            except OSError:
                failures.append("alert delivery failed")
    if heartbeat_url:
        try:
            send(heartbeat_url, None)
        except OSError:
            failures.append("external heartbeat delivery failed")
    return result, failures
