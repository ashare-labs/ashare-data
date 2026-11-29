"""Point-in-time observations, capture failure, old pins, verified archive and CLI."""

from datetime import datetime
import gzip
import hashlib
import json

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


def test_daily_release_retains_success_and_failure_without_carry_forward(tmp_path, monkeypatch, capsys):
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
        assert reader.coverage(kind, name, days=days) == [
            {"date": days[0], "status": "received", "members": 1},
            {"date": days[1], "status": "failed", "members": 0},
            {"date": days[2], "status": "missing", "members": 0},
        ]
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
