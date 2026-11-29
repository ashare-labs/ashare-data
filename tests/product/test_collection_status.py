from datetime import datetime
import fcntl
import json

from ashare_data.product.collection_status import (
    CHINA, evaluate, expected_day, load_jobs, monitor, save,
)
from ashare_data.storage.market_release import ReleaseWriter
from test_market_release import chunk, manifest, metadata


def at(day, hour=23):
    return datetime.fromisoformat(f"{day}T{hour:02d}:00:00").replace(tzinfo=CHINA)


def configuration(tmp):
    return {
        "release_root": str(tmp / "formal"),
        "feeds": [
            {"id": "equity", "label": "个股", "frequency": "session",
             "tables": ["bars_1d"], "asset_class": "equity", "coverage_kind": "daily"},
            {"id": "benchmarks", "label": "基准", "frequency": "session",
             "tables": ["bars_1d"], "securities": ["000300.XSHG", "000905.XSHG"]},
            {"id": "filing", "label": "财报", "frequency": "event",
             "job": "registry", "item": "filings"},
        ],
        "jobs": {"registry": str(tmp / "latest.json")},
    }


def formal_sample(path):
    with ReleaseWriter(path, free_reserve_bytes=0) as writer:
        meta = metadata(writer)
        # Test the same immutable object contract and pointer as production.
        desc = chunk(writer, 11)
        value = manifest(meta, [desc])
        value["free_daily_coverage"] = {
            "2024-01-02": {"scope_count": 5, "kinds": {
                "daily": {"states": {"complete": 3, "suspended": 1, "partial": 1}},
            }},
        }
        return writer.publish(value, expected_parent=None)


def test_real_release_and_registry_do_not_share_watermark(tmp_path):
    config = configuration(tmp_path)
    pointer = formal_sample(tmp_path / "formal")
    save(tmp_path / "latest.json", {"actual_run_at": "2024-01-03T22:30:00+08:00",
         "items": {"filings": {"day": "2024-01-03", "complete": True}},
         "formal_published": False, "profile": "/do/not/expose", "health": {"complete_count": 9}})
    report, failures = monitor(config, report_path=tmp_path / "report.json", now=at("2024-01-03"))
    assert not failures
    assert report["formal_release"] == {"id": 1, "sha256": pointer["sha256"]}
    assert report["data"][0]["official_date"] == "2024-01-02"
    assert report["data"][0]["status"] == "calendar_unknown"
    assert report["data"][1]["official_date"] is None
    assert report["data"][2]["official_date"] is None
    assert report["data"][2]["status"] == "checked"
    assert report["jobs"][0]["completed"] == 9
    assert "/do/not/expose" not in (tmp_path / "report.json").read_text()


def test_session_cutoff_and_closed_days_and_event_checkout(tmp_path):
    config = configuration(tmp_path)
    formal = {
        "sessions": ["2024-01-02", "2024-01-05", "2024-01-08"],
        "calendar_through": "2024-01-08",
        "release": {"id": 3},
        "watermarks": {
            "equity": {"latest": "2024-01-05", "securities": {}},
            "benchmarks": {"latest": "2024-01-05", "securities": {
                "000300.XSHG": "2024-01-05", "000905.XSHG": None,
            }},
            "filing": {"latest": "2023-10-26", "securities": {}},
        },
        "latest_summary": {
            "2024-01-05": {"scope_count": 5, "kinds": {
                "daily": {"states": {"complete": 3, "suspended": 1, "partial": 1}},
            }},
        },
    }
    assert expected_day(at("2024-01-08", 18), config["feeds"][0], formal) == "2024-01-05"
    assert expected_day(at("2024-01-06"), config["feeds"][0], {**formal, "calendar_through": "2024-01-05"}) == "2024-01-05"
    assert expected_day(at("2024-01-09"), config["feeds"][0], formal) is None
    report = evaluate(config, formal, {"registry": {
        "actual_run_at": "2024-01-06T22:30:00+08:00",
        "items": {"filings": {"day": "2024-01-06", "complete": True}},
    }}, at("2024-01-06"))
    equity, benchmark, filing = report["data"]
    assert (equity["status"], equity["expected_scopes"], equity["unresolved_scopes"]) == ("partial", 4, 1)
    assert (benchmark["status"], benchmark["expected_scopes"], benchmark["unresolved_scopes"]) == ("partial", 2, 1)
    assert (filing["status"], filing["official_date"], filing["expected_date"]) == ("checked", "2023-10-26", None)
    older = evaluate(config, formal, {"registry": None}, at("2024-01-08"))
    assert older["data"][0]["status"] == "lagging"
    assert older["data"][2]["status"] == "unavailable"


def test_transition_alert_retries_and_heartbeat_is_independent(tmp_path):
    config = configuration(tmp_path)
    report = tmp_path / "report.json"
    messages = []

    def send(url, payload):
        messages.append((url, payload))

    def fail_alert(url, payload):
        if payload is not None:
            raise OSError
        send(url, payload)

    options = dict(report_path=report, now=at("2024-01-03"),
                   alert_url="alert", heartbeat_url="deadman")
    result, failures = monitor(config, send=fail_alert, **options)
    assert failures == ["alert delivery failed"] and json.loads(report.read_text()) == result
    assert messages == [("deadman", None)]
    monitor(config, send=send, **options)
    monitor(config, send=send, **options)
    alerts = [value for destination, value in messages if destination == "alert"]
    assert len(alerts) == 1 and set(alerts[0]["opened"]) == {"formal:unavailable"}
    assert sum(destination == "deadman" for destination, _ in messages) == 3
    formal_sample(tmp_path / "formal")
    monitor(config, send=send, **options)
    assert ("alert", {"opened": {
        "equity:calendar_unknown": "个股：交易日历未覆盖目标日期",
        "benchmarks:calendar_unknown": "基准：交易日历未覆盖目标日期",
        "filing:unavailable": "财报：状态不可用",
    }, "recovered": {"formal:unavailable": "正式库不可读（检查外置盘和发布清单）"}}) in messages


def test_active_lock_without_fabricating_last_completed_run(tmp_path):
    path = tmp_path / "registry.lock"
    with path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert load_jobs({"registry": {"lock": str(path), "report": str(tmp_path / "absent")}}) == {
            "registry": {"active": True},
        }
    assert load_jobs({"registry": {"lock": str(path), "report": str(tmp_path / "absent")}}) == {
        "registry": None,
    }



def test_verified_holiday_is_not_a_missed_run_and_stalled_job_faults(tmp_path):
    config = configuration(tmp_path)
    feed = config["feeds"][0]
    now = at("2024-01-03")
    assert expected_day(now, feed, {"sessions": ["2024-01-02"], "closed": ["2024-01-03"]}) == "2024-01-02"
    assert expected_day(now, feed, {"sessions": ["2024-01-02"], "closed": []}) is None
    report = tmp_path / "running.json"
    save(report, {"actual_run_at": "2024-01-03T22:55:00+08:00", "status": "running"})
    job = {"market": {"report": str(report), "run_timeout_seconds": 60}}
    assert load_jobs(job, now)["market"]["status"] == "failed"
    job["market"]["run_timeout_seconds"] = 600
    assert load_jobs(job, now)["market"]["status"] == "running"


def test_running_retry_does_not_resolve_previous_alert(tmp_path):
    config = configuration(tmp_path)
    formal_sample(tmp_path / "formal")
    lock = tmp_path / "retry.lock"
    source = tmp_path / "latest.json"
    config["jobs"]["registry"] = {"report": str(source), "lock": str(lock)}
    save(source, {"actual_run_at": "2024-01-03T22:30:00+08:00", "status": "failed",
                  "items": {"filings": {"day": "2024-01-03", "error": "source unavailable"}}})
    notices = []
    options = dict(report_path=tmp_path / "report.json", now=at("2024-01-03"), alert_url="test",
                   send=lambda _, payload: notices.append(payload))
    monitor(config, **options)
    assert "filing:failed" in notices[-1]["opened"]
    with lock.open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        result, _ = monitor(config, **options)
        assert result["data"][-1]["status"] == "running"
        assert len(notices) == 1
    save(source, {"actual_run_at": "2024-01-03T22:55:00+08:00",
                  "items": {"filings": {"day": "2024-01-03", "complete": True}}})
    monitor(config, **options)
    assert "filing:failed" in notices[-1]["recovered"]


def test_offline_repair_counts_only_same_receipt_and_distinct_scopes(tmp_path):
    from ashare_data.product.collection_status import formal_summary, unresolved
    from ashare_data.storage.market_release import MarketRelease

    formal_root = tmp_path / "formal"
    formal_sample(formal_root)
    parent = MarketRelease(formal_root)
    day = "2024-01-02"
    repair = dict(day=day, kind="daily", security="600000.XSHG", collection_digest="active")
    body = dict(parent.manifest)
    body["free_daily_updates"] = {day: "active"}
    body["offline_bar_imports"] = {
        "first": {"repaired_gaps": [repair, dict(repair, security="000001.XSHE", collection_digest="stale")]},
        "second": {"repaired_gaps": [repair]},
    }
    with ReleaseWriter(formal_root, free_reserve_bytes=0) as writer:
        writer.publish(body, expected_parent=parent.release_id, verify_unchanged=False)
    feeds = configuration(tmp_path)["feeds"]
    snapshot = formal_summary(MarketRelease(formal_root), feeds)
    assert snapshot["repaired_scopes"] == {day: {"daily": 1}}
    assert unresolved(snapshot, feeds[0], day) == (4, 0)
