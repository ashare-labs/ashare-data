"""Read admitted Eastmoney block-trade batches written by the existing Mini owner."""

from datetime import datetime
from decimal import Decimal
import json
import re

from ashare_data.core.model import require
from ashare_data.storage.market_release import MarketRelease, sha_file

CONTRACT = "eastmoney_block_trades"
ADMISSION = "block-trade-admission"
FIELDS = ("SECUCODE", "TRADE_DATE", "DEAL_PRICE", "DEAL_VOLUME", "DEAL_AMT",
          "PREMIUM_RATIO", "source_trade_group", "source_occurrence")


def items(release):
    return release.manifest.get(CONTRACT, [])


def checked_payload(root, item):
    obj = item["data"]
    path = root / obj["path"]
    require(path.parent == root / "data/events/eastmoney_block_trades"
            and path.name == obj["sha256"] + ".json" and not path.is_symlink()
            and path.is_file() and path.stat().st_size == obj["bytes"] and sha_file(path) == obj["sha256"],
            "BLOCK_DATA", "Block-trade object differs from immutable descriptor")
    body = json.loads(path.read_bytes())
    rows = body["records"]
    require(bool(rows) and all(
        set(row) == set(FIELDS)
        and re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", row["SECUCODE"])
        and re.fullmatch(r"[a-f0-9]{64}", row["source_trade_group"])
        and type(row["source_occurrence"]) is int and row["source_occurrence"] >= 1
        and all(Decimal(str(row[k])).is_finite() and Decimal(str(row[k])) > 0
                for k in ("DEAL_PRICE", "DEAL_VOLUME", "DEAL_AMT"))
        for row in rows
    ) and len(rows) == item["rows"] == len({(r["source_trade_group"], r["source_occurrence"]) for r in rows})
            and min(r["TRADE_DATE"][:10] for r in rows) == item["first_date"]
            and max(r["TRADE_DATE"][:10] for r in rows) == item["last_date"]
            and body["capture_id"] == item["capture_id"] and body["observed_at"] == item["observed_at"],
            "BLOCK_DATA", "Block-trade metadata or records differ")
    return rows


def validate_append(writer, parent, manifest):
    old, new = items(parent), manifest[CONTRACT]
    require({k: v for k, v in manifest.items() if k != CONTRACT}
            == {k: v for k, v in parent.manifest.items() if k != CONTRACT}
            and len(new) == len(old) + 1 and new[:-1] == old,
            "BLOCK_APPEND", "Append one batch without changing the inherited release")
    item = new[-1]
    require(item["parent_sha256"] == parent.sha256 and item["release_id"] == parent.release_id + 1
            and (not old or old[-1]["last_date"] < item["first_date"])
            and all(x["capture_id"] != item["capture_id"] for x in old),
            "BLOCK_APPEND", "New batch overlaps history or has the wrong parent")
    checked_payload(writer.root, item)


def strategy_records(release, security, start, end, cutoff, limit):
    result = []
    for item in items(release):
        if item["last_date"] < start or item["first_date"] > end:
            continue
        path = release.root / ADMISSION / (item["capture_id"] + ".json")
        if not path.is_file():
            continue
        receipt = json.loads(path.read_bytes())
        if cutoff < max(datetime.fromisoformat(receipt["readback_at"]),
                        datetime.fromisoformat(item["observed_at"])):
            continue
        origin = MarketRelease(release.root, item["release_id"], expected_manifest_sha256=receipt["sha256"])
        require(receipt["capture_id"] == item["capture_id"] and receipt["release_id"] == origin.release_id
                and items(origin)[-1] == item, "BLOCK_ADMISSION", "Unverified originating release admission")
        for row in checked_payload(release.root, item):
            if row["SECUCODE"] == security and start <= row["TRADE_DATE"][:10] <= end:
                result.append({
                    "security": security, "trade_date": row["TRADE_DATE"][:10],
                    "trade_group": row["source_trade_group"], "occurrence": row["source_occurrence"],
                    "price": row["DEAL_PRICE"], "shares": row["DEAL_VOLUME"], "amount": row["DEAL_AMT"],
                    "premium_ratio": row["PREMIUM_RATIO"], "observed_at": item["observed_at"],
                })
    return sorted(result, key=lambda r: (r["trade_date"], r["trade_group"], r["occurrence"]))[:limit]
