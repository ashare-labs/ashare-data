"""Point-in-time observations, capture failure, old pins, verified archive and CLI."""

from datetime import datetime
import gzip
import hashlib
import json
import sqlite3

import pytest

from ashare_data.cli import main
from ashare_data.core.model import DataError
from ashare_data.product.membership import ReleasedMembership
from ashare_data.providers.free_updates import membership_history as history
from ashare_data.storage.market_release import ReleaseWriter, MarketRelease
from ashare_data.storage.membership_release import CONTRACT, TZ, publish
from test_market_release import metadata, manifest


class Clock(datetime):
    current = datetime(2026, 10, 26, 15, 30, tzinfo=TZ)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)


class Capture:
    def __init__(self, root, urls):
        self.root, self.urls, self.receipts = root, urls, []
        self.dataset_metadata = {}
        root.mkdir(exist_ok=True, parents=True)

    def get(self, url):
        body = self.urls[url]
        if isinstance(body, Exception):
            raise body
        digest = hashlib.sha256(body).hexdigest()
        (self.root / (digest + ".gz")).write_bytes(gzip.compress(body))
        self.receipts.append(dict(url=url, status=200, received_at=Clock.current.isoformat(),
                                  sha256=digest, bytes=len(body)))
        return body


def _setup_release(root):
    with ReleaseWriter(root) as writer:
        return writer.publish(manifest(metadata(writer), []), expected_parent=None)


def _patch_sources(monkeypatch):
    from ashare_data.providers.free_updates.free_update_industry_directory import MEASURES

    def native_index(capture, params):
        code = params["symbol"]
        payload = capture.get("https://oss-ch.csindex.com.cn/" + code)
        return [dict(日期="2026-10-23T00:00:00.000", 成分券代码=stock, 成分券名称=stock,
                     交易所="深圳证券交易所")
                for stock in payload.decode().split()]

    tags = "".join(f'<div class="lg-sw-industries-pepb"><span class="value">10</span>'
                   f'<span class="{key}">p</span></div>' for key in MEASURES)
    directory = []
    for level in (1, 2, 3):
        parent = f'<span class="parent-industry-name">[行业{level-1}]</span>' if level > 1 else ""
        code = f"80101{level}.SI"
        directory.append(f'<div id="level{level}Items"><li class="level{level}Item">'
                         f'<div class="lg-industries-item" id="{code}">'
                         f'<div class="lg-industries-item-chinese-title">{code}</div>'
                         f'<div class="lg-industries-item-number">行业{level}(1){parent}</div>'
                         f'<div class="lg-sw-industries-item-value">{tags}</div></div></li></div>')
    def native_sw(capture, params, level):
        stock = capture.get("https://legulegu.com/" + params["symbol"]).decode()
        return [{"股票代码": stock, "股票简称": stock, f"申万{level}级": "行业1"}]

    monkeypatch.setattr(history, "collect_index_components", native_index)
    monkeypatch.setattr(history, "sw_members", native_sw)
    monkeypatch.setattr(history, "datetime", Clock)
    return "".join(directory).encode()


def test_daily_release_retains_exact_gaps_and_marks_bounded_carry(tmp_path, monkeypatch, capsys):
    directory = _patch_sources(monkeypatch)
    root, stage = tmp_path / "formal", tmp_path / "staging"
    original = _setup_release(root)
    csi = "https://oss-ch.csindex.com.cn/000012"
    sw = "https://legulegu.com/801011.SI"
    Clock.current = datetime(2026, 10, 26, 15, 30, tzinfo=TZ)
    source = Capture(stage / "raw", {csi: b"000001", history.URL: directory, sw: b"000001.SZ"})
    result = history.collect(stage, benchmarks={"000012": 1}, industry_levels=(1,), capture=source)
    assert [x["status"] for x in result["captures"]] == ["received", "received"]
    paths = [x["path"] for x in result["captures"]]
    assert publish(root, paths)["published"] == 2
    assert publish(root, paths)["published"] == 0
    fixed = ReleasedMembership(root)
    old = ReleasedMembership(root, original["release_id"], manifest_sha256=original["sha256"])

    args = ["membership", "read", "--release-root", str(root), "csi_index", "000012",
            "--date", "2026-10-26", "--as-of"]
    assert main([*args, "2026-10-26T15:31:00+08:00"]) == 0
    good = json.loads(capsys.readouterr().out)
    assert good["members"] == [{"security": "000001.XSHE", "name": "000001"}]
    assert good["source"]["source_date_label"] == "2026-10-23"
    assert good["effective_from"] is None and good["observed_at"] == "2026-10-26T15:30:00+08:00"
    assert main([*args, "2026-10-26T07:29:59Z"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "missing"
    assert old.snapshot("csi_index", "000012", date="2026-10-26",
                        as_of="2026-10-26T15:31:00+08:00")["status"] == "missing"

    Clock.current = datetime(2026, 10, 27, 15, 30, tzinfo=TZ)
    source = Capture(stage / "raw", {csi: b"000001 000002", history.URL: ValueError("HTTP 503")})
    failed = history.collect(stage, benchmarks={"000012": 1}, industry_levels=(1,), capture=source)
    assert all(row["status"] == "failed" for row in failed["captures"])
    assert failed["discovery_errors"] == {"sw_directory": "HTTP 503"}
    publish(root, [row["path"] for row in failed["captures"]])
    days = ["2026-10-26", "2026-10-27", "2026-10-28"]
    reader = ReleasedMembership(root)
    for kind, name in (("csi_index", "000012"), ("sw_industry", "801011.SI")):
        rows = reader.coverage(kind, name, days=days)
        assert [(r["status"], r["stale"], r["age_days"], r["members"], r["usable_members"]) for r in rows] == [
            ("received", False, 0, 1, 1),
            ("failed", True, 1, 0, 1),
            ("missing", True, 2, 0, 1),
        ]
        assert rows[1]["snapshot_date"] == rows[2]["snapshot_date"] == days[0]
        cutoff = "2026-11-03T15:00:00+08:00"
        assert reader.snapshot(kind, name, date="2026-11-02", as_of=cutoff)["age_days"] == 7
        expired = reader.snapshot(kind, name, date="2026-11-03", as_of=cutoff)
        assert expired["status"] == "missing" and expired["carry_blocked"] == "expired"
    strict = ["membership", "read", "--release-root", str(root), "csi_index", "000012",
              "--date", days[2], "--as-of", days[2] + "T18:00:00+08:00", "--exact"]
    assert main(strict) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "missing"
    assert fixed.coverage("csi_index", "000012", days=days)[1]["status"] == "missing"
    last = MarketRelease(root)
    with ReleaseWriter(root) as writer, pytest.raises(DataError, match="Preserve all prior"):
        writer.publish({k: v for k, v in last.manifest.items() if k != CONTRACT},
                       expected_parent=last.release_id)


def test_receipt_body_and_projection_are_replayed_before_publication(tmp_path, monkeypatch):
    _patch_sources(monkeypatch)
    Clock.current = datetime(2026, 10, 26, 15, 30, tzinfo=TZ)
    root, stage = tmp_path / "formal", tmp_path / "staging"
    original = _setup_release(root)
    source = Capture(stage / "raw", {"https://oss-ch.csindex.com.cn/000012": b"000001"})
    row, = history.collect(stage, benchmarks={"000012": 1}, industry_levels=(),
                           capture=source)["captures"]
    from pathlib import Path
    path = Path(row["path"])
    event = json.loads(path.read_bytes())
    event["members"][0]["security"] = "000002.XSHE"
    path.write_text(json.dumps(event))
    with pytest.raises(ValueError, match="differs from the captured"):
        publish(root, [path])
    assert MarketRelease(root).release_id == original["release_id"]


def test_reviewed_history_enforces_visibility_interval_and_artifact(tmp_path):
    root, stage = tmp_path / "formal", tmp_path / "staging"
    _setup_release(root)
    archive = tmp_path / "archive.json"
    value = {"schema": "ad.reviewed_historical_membership.v1", "kind": "csi_index", "group": "000012",
             "effective_from": "2024-01-05", "effective_through": "2024-01-08",
             "published_at": "2024-01-05T15:30:00+08:00", "expected_count": 1,
             "members": [{"security": "000001.XSHE", "name": "Issuer"}],
             "evidence": {"authority": "Fixture index publisher", "document_id": "ann-2024-01-05",
                          "archive_url": "https://example.com/archive/ann-2024-01-05"}}
    archive.write_text(json.dumps(value))
    path = history.stage_historical(stage, archive)
    assert history.stage_historical(stage, archive) == path
    publish(root, [path])
    read = ReleasedMembership(root)
    assert read.snapshot("csi_index", "000012", date="2024-01-05",
                         as_of="2024-01-05T15:29:00+08:00")["status"] == "missing"
    good = read.snapshot("csi_index", "000012", date="2024-01-08",
                         as_of="2024-01-08T09:30:00+08:00")
    assert good["status"] == "received" and good["effective_from"] == "2024-01-05"
    assert read.coverage("csi_index", "000012", days=["2024-01-09"])[0]["status"] == "missing"
    value["evidence"]["archive_url"] = "https://oss-ch.csindex.com.cn/autofile/cons/000012cons.xls"
    archive.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="current-only source"):
        history.stage_historical(stage, archive)


def test_carry_stops_at_visible_reviewed_boundary_and_never_backfills(tmp_path, monkeypatch):
    _patch_sources(monkeypatch)
    root, stage = tmp_path / "formal", tmp_path / "stage"
    _setup_release(root)
    endpoint = "https://oss-ch.csindex.com.cn/000012"
    for n, stock in [(26, b"000001"), (30, b"000003")]:
        Clock.current = datetime(2026, 10, n, 18, tzinfo=TZ)
        (event,) = history.collect(stage, benchmarks={"000012": 1}, industry_levels=(),
                                   capture=Capture(stage / "raw", {endpoint: stock}))["captures"]
        publish(root, [event["path"]])
    archive = tmp_path / "archive.json"
    archive.write_text(json.dumps({
        "schema": "ad.reviewed_historical_membership.v1", "kind": "csi_index", "group": "000012",
        "effective_from": "2026-10-27", "effective_through": "2026-10-27",
        "published_at": "2026-10-28T17:00:00+08:00", "expected_count": 1,
        "members": [{"security": "000002.XSHE", "name": "separate evidence"}],
        "evidence": {"authority": "reviewed fixture", "document_id": "A", "archive_url": "https://example.com/a"},
    }))
    publish(root, [history.stage_historical(stage, archive)])
    reader = ReleasedMembership(root)

    def lookup(n, as_of):
        return reader.snapshot("csi_index", "000012", date=f"2026-10-{n}", as_of=as_of)

    assert lookup(25, "2026-10-26T22:00:00+08:00")["status"] == "missing"
    before = lookup(28, "2026-10-28T16:59:00+08:00")
    assert before["stale"] and before["members"][0]["security"] == "000001.XSHE"
    reviewed = lookup(27, "2026-10-28T17:00:00+08:00")
    assert not reviewed["stale"] and reviewed["members"][0]["security"] == "000002.XSHE"
    gap = lookup(28, "2026-10-30T22:00:00+08:00")
    assert gap["status"] == "missing" and gap["carry_blocked"] == "reviewed_boundary"
    after = lookup(31, "2026-10-31T12:00:00+08:00")
    assert after["stale"] and after["members"][0]["security"] == "000003.XSHE"


def test_scheduled_retry_only_failed_groups_and_respects_verified_calendar(tmp_path, monkeypatch, capsys):
    import ashare_data.cli.membership as entry

    directory = _patch_sources(monkeypatch)
    monkeypatch.setattr(entry, "datetime", Clock)
    root, stage, db = tmp_path / "formal", tmp_path / "stage", tmp_path / "control.sqlite3"
    _setup_release(root)
    with sqlite3.connect(db) as control:
        control.execute("CREATE TABLE calendar(day TEXT PRIMARY KEY, is_open INTEGER)")
        control.executemany("INSERT INTO calendar VALUES (?, ?)", [("2026-10-26", 0), ("2026-10-27", 1)])
    csi = "https://oss-ch.csindex.com.cn/000012"
    sw1, sw2 = "https://legulegu.com/801011.SI", "https://legulegu.com/801012.SI"
    values = {csi: b"000001", sw1: b"000001.SZ", sw2: b"830799.BJ",
              history.URL: directory}
    calls = []
    native_collect = history.collect

    class Probe(Capture):
        def get(self, url):
            calls.append(url)
            return super().get(url)

    monkeypatch.setattr(history, "collect", lambda *a, **kw: native_collect(
        *a, **kw, capture=Probe(stage / "raw", values)))
    args = ["membership", "run", "--due", "--staging", str(stage),
            "--release-root", str(root), "--calendar-db", str(db), "--benchmark", "000012=1",
            "--industry-level", "1", "--industry-level", "2"]
    Clock.current = datetime(2026, 10, 26, 18, tzinfo=TZ)
    assert main(args) == 0 and not calls
    Clock.current = datetime(2026, 10, 27, 18, tzinfo=TZ)
    values[history.URL] = ValueError("directory temporarily unavailable")
    assert main(args) == 1 and calls == [csi, history.URL]
    assert json.loads(capsys.readouterr().out)["captures"][0]["status"] == "received"
    calls.clear()
    Clock.current = datetime(2026, 10, 27, 18, 15, tzinfo=TZ)
    values[history.URL] = directory
    values[sw2] = ValueError("group temporarily unavailable")
    assert main(args) == 1 and calls == [history.URL, sw1, sw2]
    calls.clear()
    Clock.current = datetime(2026, 10, 27, 18, 30, tzinfo=TZ)
    values[sw2] = b"830799.BJ"
    assert main(args) == 0 and calls == [history.URL, sw2]
    calls.clear()
    assert main(args) == 0 and not calls
    recovered = ReleasedMembership(root).snapshot(
        "sw_industry", "801012.SI", date="2026-10-27", as_of="2026-10-27T18:31:00+08:00")
    assert not recovered["stale"] and recovered["members"][0]["security"] == "BJ.830799"


def test_bse_membership_is_price_identity_and_good_capture_survives_same_day_retry(tmp_path, monkeypatch):
    directory = _patch_sources(monkeypatch)
    root, stage = tmp_path / "formal", tmp_path / "stage"
    _setup_release(root)
    sw = "https://legulegu.com/801011.SI"
    for hour, body in [(17, ValueError("503")), (18, b"830799.BJ"), (20, ValueError("503"))]:
        Clock.current = datetime(2026, 10, 26, hour, tzinfo=TZ)
        source = Capture(stage / "raw", {history.URL: directory, sw: body})
        (event,) = history.collect(stage, benchmarks={}, industry_levels=(1,), capture=source)["captures"]
        publish(root, [event["path"]])
    reader = ReleasedMembership(root)
    before = reader.snapshot("sw_industry", "801011.SI", date="2026-10-26", as_of="2026-10-26T17:30:00+08:00")
    assert before["status"] == "failed"
    after = reader.snapshot("sw_industry", "801011.SI", date="2026-10-26", as_of="2026-10-26T22:00:00+08:00")
    assert after["status"] == "received" and after["observed_at"] == "2026-10-26T18:00:00+08:00"
    assert after["members"] == [{"security": "BJ.830799", "name": "830799.BJ"}]
    for code in ("BJ.830799", "830799.XBSE"):
        assert reader.industries(code, date="2026-10-26", as_of="2026-10-26T22:00:00+08:00",
                                 groups=["801011.SI"])["industries"] == ["801011.SI"]
    assert reader.coverage("sw_industry","801011.SI",days=["2026-10-27"])[0]["status"] == "missing"


def test_scheduled_publish_defers_when_volume_unmounted_or_writer_busy(tmp_path, monkeypatch, capsys):
    _patch_sources(monkeypatch)
    root, stage = tmp_path / "volume" / "formal", tmp_path / "stage"
    Clock.current = datetime(2026, 10, 26, 18, tzinfo=TZ)
    native_collect = history.collect
    source = Capture(stage / "raw", {"https://oss-ch.csindex.com.cn/000012": b"000001"})
    monkeypatch.setattr(history, "collect", lambda *a, **kw: native_collect(*a, capture=source, **kw))
    args = ["membership", "run","--release-root",str(root),"--staging",str(stage),
            "--benchmark","000012=1","--no-industry"]
    assert main(args) == 0
    deferred = json.loads(capsys.readouterr().out)
    assert deferred["publication"]["deferred"] and not root.parent.exists()
    staged = list((stage / "snapshots").glob("*.json"))
    assert staged and json.loads(staged[0].read_bytes())["status"] == "received"
    _setup_release(root)
    with ReleaseWriter(root):
        assert main(args) == 0
        assert json.loads(capsys.readouterr().out)["publication"]["reason"] == "writer_busy"
    assert main(["membership", "publish", "--staging", str(stage), "--release-root", str(root)]) == 0
    assert json.loads(capsys.readouterr().out)["published"] == 1


def test_legacy_bse_rows_and_historical_archive_preserve_source_identity(tmp_path):
    from ashare_data.storage.membership_release import member_rows, validate
    root, stage = tmp_path / "formal", tmp_path / "stage"
    _setup_release(root)
    archive = tmp_path / "archive.json"
    value = dict(schema="ad.reviewed_historical_membership.v1", kind="sw_industry", group="801011.SI",
                 members=[dict(security="830799.XBSE", name="example")], expected_count=1,
                 evidence=dict(authority="reviewed fixture",document_id="A",archive_url="https://example.com/a"),
                 effective_from="2024-01-05",effective_through="2024-01-06",published_at="2024-01-04T17:00:00+08:00")
    archive.write_text(json.dumps(value))
    path = history.stage_historical(stage, archive)
    event = json.loads(path.read_bytes())
    assert event["members"] == member_rows(value["members"])
    # A previously staged/committed v1 object preserves original bytes and still resolves explicitly.
    event["members"] = value["members"]
    path.write_text(json.dumps(event))
    receipt = publish(root, [path])
    projected = ReleasedMembership(root, receipt["release_id"],manifest_sha256=receipt["sha256"]).snapshot(
        "sw_industry", "801011.SI",date="2024-01-05",as_of="2024-01-05T18:00:00+08:00")
    assert projected["members"] == [{"security":"BJ.830799","name":"example"}]
    assert json.loads(path.read_bytes())["members"] == value["members"]
    with pytest.raises(DataError,match="duplicate"):
        validate({**event,"members":value["members"]+projected["members"],"expected_count":2})


def test_due_scheduler_retries_only_publication(tmp_path, monkeypatch, capsys):
    from datetime import datetime
    from ashare_data.cli import membership as cli
    from ashare_data.providers.free_updates import membership_history
    from zoneinfo import ZoneInfo

    class Clock:
        at = datetime(2026, 11, 27, 18, tzinfo=ZoneInfo("Asia/Shanghai"))

        @classmethod
        def now(cls, _):
            return cls.at

    calls = []
    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(membership_history, "collect", lambda *_, **__: (
        calls.append("collect") or {"discovery_errors": [], "captures": []}
    ))

    def publish(*_, **__):
        calls.append("publish")
        return {"deferred": calls.count("publish") == 1}

    monkeypatch.setattr(cli, "publish", publish)
    argv = ["run", "--due", "--staging", str(tmp_path / "stage"), "--release-root", str(tmp_path / "formal")]
    assert cli.main(argv) == 0
    Clock.at = datetime(2026, 11, 28, 0, 5, tzinfo=Clock.at.tzinfo)
    assert cli.main(argv) == cli.main(argv) == 0
    assert calls == ["collect", "publish", "publish"]
    assert '"collection_day": "2026-11-27"' in capsys.readouterr().out
