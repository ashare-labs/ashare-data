"""Normalize already reviewed public-source feeds for scheduled reference publication."""

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import gzip
import hashlib
import json
from pathlib import Path

from ashare_data.financials import expansion as e
from ashare_data.market.daily_increment import load_bao
from ashare_data.providers.daily_sources import equity_security
from ashare_data.storage.scheduled_facts import exact_day, row

FAMILIES = (*e.STATEMENTS, "sina_actions")
BAO_FAMILIES = ("query_stock_basic", "query_daily_history_k_AStock", "query_daily_adjust_factor")


def source_symbol(security):
    symbol, _, venue = security.partition(".")
    return {"XSHG": "sh", "XSHE": "sz"}[venue] + symbol


def capture_scope(release, day, shards, requested=()):
    # Stable code assignment keeps existing names on the same rotation slot when new ones list.
    ordinal = date.fromisoformat(day).toordinal() % shards
    requested = set(requested)
    if requested - release.identifiers.keys():
        raise ValueError("Requested security isn't in the selected formal release")
    candidates = []
    for security, item in sorted(release.instruments.items()):
        if item.get("asset_class", "equity") != "equity":
            continue
        if not security.endswith((".XSHG", ".XSHE")) or len(security) != 11 or equity_security(source_symbol(security)) != security:
            continue
        if requested and security not in requested:
            continue
        if not requested and int(hashlib.sha256(security.encode()).hexdigest(), 16) % shards != ordinal:
            continue
        candidates.append(security)
    if requested - set(candidates):
        raise ValueError("Requested security has no reviewed Sina financial/action identity")
    return candidates


def prepare_sina(root, day, securities, *, lookback_days, families_by_security=None):
    """Create one reproducible daily batch, backed by existing Sina worker and originals."""
    root = Path(root)
    scope_day = date.fromisoformat(exact_day(day))
    start = (scope_day - timedelta(days=lookback_days)).isoformat()
    tasks = []
    for security in securities:
        symbol = source_symbol(security)
        tasks.extend(
            dict(id=f"{kind}-{symbol}", kind=kind, symbol=symbol,
                 ipo=None, out=None, url=e.url_for(kind, symbol))
            for kind in ((families_by_security or {}).get(security) or FAMILIES)
        )
    universe = e.encoded(dict(securities=securities, date=day))
    tasks_raw = e.encoded(tasks)
    manifest = dict(schema=e.SCHEMA, target_start=start, target_end=day,
                    tasks_sha256=e.digest(tasks_raw), universe_sha256=e.digest(universe),
                    baseline_codes=len(securities), target_codes=len(securities),
                    planned_tasks=len(tasks), source_families=FAMILIES,
                    daily_database=None)
    for name, body in (("universe.json", universe), ("tasks.json", tasks_raw),
                       ("manifest.json", e.encoded(manifest))):
        e.immutable(root / name, body)


def sina_observations(root, day):
    root, manifest, tasks = e.load_batch(root)
    records, gaps = [], []
    for task in tasks:
        security = e.security(task["symbol"])
        path = root / "receipts" / (task["id"] + ".json")
        if not path.exists():
            gaps.append(dict(task=task["id"], state="pending"))
            continue
        receipt = json.loads(path.read_bytes())
        if not receipt.get("normalized") or receipt.get("state") not in {
            "complete", "partial_source", "empty_unknown"
        }:
            gaps.append(dict(task=task["id"], state=receipt.get("state", "unknown")))
            continue
        e.verify_receipt(root, receipt)
        observed = receipt["observed_at"]
        sha = receipt["attempts"][-1]["response_sha256"]
        raw = gzip.decompress((root / receipt["raw"]["path"]).read_bytes())
        if e.digest(raw) != sha:
            raise ValueError("Retained Sina body differs from receipt")
        normalized = gzip.decompress((root / receipt["normalized"]["path"]).read_bytes())
        parsed = [json.loads(line) for line in normalized.splitlines()]
        # Parse retained originals with the existing reviewed source adapter rather than trust
        # detached normalized bytes. In particular don't attach an older capture timestamp.
        parser = e.parse_financial if task["kind"] in FAMILIES[:3] else e.parse_reference
        originals, coverage = parser(raw, task, manifest["target_start"], manifest["target_end"])
        verified = [dict(v, observed_at=observed, response_sha256=sha) for v in originals]
        if verified != parsed:
            raise ValueError("Sina normalized receipt is inconsistent with retained originals")
        for v in parsed:
            if v["security"] != security or v["observed_at"] != observed or v["response_sha256"] != sha:
                raise ValueError("Sina normalized values do not match source capture")
            if task["kind"] in e.STATEMENTS:
                if v["announcement_date"] and not v["period_end"] <= v["announcement_date"] <= day:
                    gaps.append(dict(task=task["id"], state="inconsistent_disclosure_date"))
                    continue
                records.append(row("filing", security, v["statement"], v["period_end"],
                                   observed, "sina", sha, v))
            elif v.get("category") == "actions":
                item = v["observation"]
                dates = item["fields"]
                # Never convert plans/unclassified rows into economic entitlements.
                if item["type"] == "distribution":
                    if item["source_status"] != "实施" or not dates.get("ex_date"):
                        gaps.append(dict(task=task["id"], state="unresolved_action_identity"))
                        continue
                    effective = dates["ex_date"]
                elif item["type"] == "rights_issue":
                    effective = dates.get("ex_date") or dates.get("subscription_start") or dates.get("record_date")
                    if not effective:
                        gaps.append(dict(task=task["id"], state="unresolved_action_identity"))
                        continue
                else:
                    continue
                key = "|".join([item["type"], effective, dates.get("record_date") or "unknown"])
                records.append(row("distribution", security, key, effective,
                                   observed, "sina_actions", sha, item))
        state = receipt["state"]
        if state == "empty_unknown" and task["kind"] == "sina_actions" and not parsed:
            tables = coverage.get("table_states") or {}
            if (coverage == receipt["coverage"] and coverage.get("source_status") == "parsed_provider_tables"
                    and all(tables.get(name, {}).get("state") == "provider_no_rows_reported"
                            and tables[name].get("explicit_empty_marker") is True
                            for name in ("sharebonus_1", "sharebonus_2"))):
                state = "provider_reported_empty"
        if state == "empty_unknown" and task["kind"] in e.STATEMENTS and coverage == receipt["coverage"]:
            # Retain absence as a provider observation, not proof that no report exists.
            if coverage.get("pagination_complete") is True and (
                coverage.get("source_report_count") == 0 or coverage.get("target_report_count") == 0
            ):
                state = "provider_report_not_supplied"
        records.append(row("coverage", security, task["kind"], day, observed, "sina", sha,
                           dict(state=state, source_scope=receipt["coverage"],
                                window_start=manifest["target_start"], window_end=manifest["target_end"],
                                action_identity_complete=not any(g["task"] == task["id"] and
                                    g["state"] == "unresolved_action_identity" for g in gaps))))
        if state not in {"complete", "provider_reported_empty"}:
            gaps.append(dict(task=task["id"], state=state))
    return records, gaps


def optional_day(value):
    return None if value in (None, "", "--", "0000-00-00") else exact_day(value)


def bao_rows(day, batches, known):
    """Market-schedule evidence is source-specific and not an inferred state."""
    records, gaps = [], []
    for method in BAO_FAMILIES:
        batch = batches.get(method, {})
        if batch.get("status") != "ok":
            gaps.append(dict(task=method, state="source_unavailable"))
            continue
        observed, sha = batch["observed_at"], batch["capture_sha256"]
        if batch["request"]["method"] != method or (
            method != "query_stock_basic" and batch["request"]["params"].get("date") != day
        ):
            raise ValueError("BaoStock capture request differs from requested day")
        valid = set()
        for native in batch["rows"]:
            security = equity_security(native.get("code"))
            if not security or security not in known:
                continue
            if method == "query_stock_basic":
                if native.get("type") != "1":
                    continue
                try:
                    listed, exited = optional_day(native.get("ipoDate")), optional_day(native.get("outDate"))
                    if listed and exited and listed > exited:
                        raise ValueError("Exit precedes listing")
                except (TypeError, ValueError):
                    gaps.append(dict(task=method, state="invalid_lifetime", security=security))
                    continue
                if not listed and not exited:
                    continue
                fact = row("security_lifetime", security, "lifetime", listed or exited, observed,
                           "baostock", sha, dict(listed_on=listed, delisted_on=exited, native=native,
                                                 source_basis="provider_code_lifetime_not_a_historical_listing_snapshot"))
            elif method == "query_daily_history_k_AStock":
                if native.get("date") != day or native.get("adjustflag") != "3":
                    gaps.append(dict(task=method, state="invalid_date_or_basis", security=security))
                    continue
                trade = native.get("tradestatus")
                st = native.get("isST")
                if trade not in {"0", "1"} and st not in {"0", "1"}:
                    continue
                fact = row("security_status", security, "daily", day, observed, "baostock", sha,
                           dict(suspended=trade == "0" if trade in {"0", "1"} else None,
                                st=st == "1" if st in {"0", "1"} else None,
                                source_basis="explicit_daily_provider_status"))
            else:
                try:
                    if native["dividOperateDate"] != day:
                        raise ValueError("Factor effective date mismatch")
                    factors = {k: str(native[k]) for k in ("foreAdjustFactor", "backAdjustFactor", "adjustFactor")}
                    if not all((n := Decimal(v)).is_finite() and n > 0 for v in factors.values()):
                        raise ValueError("Nonpositive or nonfinite factor")
                except (KeyError, TypeError, ValueError, InvalidOperation):
                    gaps.append(dict(task=method, state="invalid_factor", security=security))
                    continue
                fact = row("factor", security, "bao_native", day, observed, "baostock", sha,
                           dict(coefficients=factors, compatibility="no_cmes_bridge", native=native))
            records.append(fact)
            valid.add(security)
        if not valid and method != "query_daily_adjust_factor":
            gaps.append(dict(task=method, state="no_usable_rows"))
    return records, gaps


def load_bao_for_day(updater, day):
    directory = Path(updater).resolve()
    index = directory / "runs" / exact_day(day) / "baostock-index.json"
    if not index.is_file():
        return {}
    captures = {}
    for method, descriptor in json.loads(index.read_bytes()).items():
        if method not in (*BAO_FAMILIES, "query_all_stock"):
            continue
        path = Path(descriptor["capture_path"]).resolve()
        if not path.is_relative_to(directory):
            raise ValueError("Retained BaoStock capture is outside updater root")
        capture = load_bao(descriptor)
        captures[method] = capture
    return captures

NOTICE_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
FINANCE_NOTICE = ("年度报告", "半年度报告", "季度报告", "财务报表", "财务报告",
                  "会计差错", "差错更正", "财务数据更正")
DISTRIBUTION_NOTICE = ("权益分派", "利润分配", "分红", "送股", "转增")
STATUS_NOTICE = ("风险警示", "停牌", "复牌", "股票上市", "终止上市", "摘牌")


def select_notices(http, start, end, release):
    """Daily full-market disclosure index; row bodies verify only title-based targeting."""
    from urllib.parse import urlencode

    start, end = exact_day(start), exact_day(end)
    lookup = {}
    for security, instrument in release.instruments.items():
        if instrument.get("asset_class", "equity") == "equity":
            symbol = security.rsplit(".", 1)[0] if not security.startswith("BJ.") else security[3:]
            lookup.setdefault(symbol, []).append(security)
    scopes, notices, unknown = {}, [], set()
    total, seen = None, set()
    for page in range(1, 151):
        params = dict(sr="-1", page_size=100, page_index=page, ann_type="A",
                      client_source="web", f_node="0", s_node="0", begin_time=start, end_time=end)
        raw, receipts = http.get(NOTICE_URL + "?" + urlencode(params), "https://data.eastmoney.com/notices/")
        payload = json.loads(raw)
        data = payload["data"]
        count, incoming = int(data["total_hits"]), data.get("list") or []
        total = count if total is None else total
        if count != total or count < 0 or count > 15000 or len(incoming) != min(100, max(0, total - (page-1)*100)):
            raise ValueError("Disclosure index changed during pagination; retry complete window")
        observed, sha = receipts[-1]["received_at"], receipts[-1]["sha256"]
        for item in incoming:
            title, native_id = item["title"], item["art_code"]
            notice_day = exact_day(item["notice_date"][:10])
            if native_id in seen or not start <= notice_day <= end:
                raise ValueError("Disclosure index has duplicate IDs or dates outside the requested window")
            seen.add(native_id)
            families = set()
            if any(word in title for word in FINANCE_NOTICE):
                families.update(e.STATEMENTS)
            if any(word in title for word in DISTRIBUTION_NOTICE):
                families.add("sina_actions")
            if not families and not any(word in title for word in STATUS_NOTICE):
                continue
            for code in item["codes"]:
                if not code.get("ann_type", "").startswith("A"):
                    continue
                symbol = code["stock_code"]
                matches = lookup.get(symbol, [])
                if len(matches) != 1:
                    unknown.add(symbol)
                    continue
                security = matches[0]
                notices.append(row("coverage", security, "ann:" + native_id, notice_day, observed,
                                   "eastmoney_disclosures", sha,
                                   dict(state="disclosure_index_observed", title=title,
                                        notice_date=notice_day, native_notice_id=native_id,
                                        requested_families=sorted(families),
                                        availability="first observed index, not official report content time")))
                if not security.startswith("BJ.") and families:
                    scopes.setdefault(security, set()).update(families)
                elif families:
                    unknown.add(symbol)
        if len(seen) == total:
            return ({k: [x for x in FAMILIES if x in v] for k, v in sorted(scopes.items())},
                    notices, dict(requested_start=start, requested_end=end, notices=total,
                                  completed_pages=page, changed_issuers=len(scopes),
                                  unmapped_or_unsupported_issuers=sorted(unknown),
                                  complete_returned_index=True))
    raise ValueError("Disclosure index did not return its declared number of rows")


def bao_distribution_rows(batch, security, year):
    """BaoStock operate-year responses supply explicit cash pay dates when available."""
    from ashare_data.providers.cmes import native_security

    params = dict(code=native_security(security).lower(), year=str(year), yearType="operate")
    if batch.get("status") != "ok":
        return [], dict(task="query_dividend_data", security=security, state="source_unavailable")
    if batch["request"] != dict(method="query_dividend_data", params=params):
        raise ValueError("Dividend request does not match its issuer and operate-year")
    required = {"code", "dividRegistDate", "dividOperateDate", "dividPayDate", "dividCashPsBeforeTax"}
    if not required <= set(batch["fields"]):
        return [], dict(task="query_dividend_data", security=security, state="unverified_source_schema")
    result = []
    for native in batch["rows"]:
        ex_date = optional_day(native["dividOperateDate"])
        if equity_security(native["code"]) != security or not ex_date or ex_date[:4] != str(year):
            raise ValueError("Invalid dividend ex-date or issuer")
        record_date = optional_day(native["dividRegistDate"])
        pay_date = optional_day(native["dividPayDate"])
        if (record_date and record_date > ex_date) or (record_date and pay_date and pay_date < record_date):
            raise ValueError("Invalid dividend date sequence")
        fields = dict(
            ex_date=ex_date, record_date=record_date, payment_date=pay_date,
            plan_announcement_date=optional_day(native.get("dividPlanAnnounceDate")),
            announcement_date=optional_day(native.get("dividPlanDate")),
            new_shares_tradable_date=optional_day(native.get("dividStockMarketDate")),
        )
        for dst, src in (("cash_per_share", "dividCashPsBeforeTax"),
                         ("bonus_share_ratio", "dividStocksPs"),
                         ("capitalization_share_ratio", "dividReserveToStockPs")):
            raw = native.get(src)
            value = None if raw in (None, "", "--") else Decimal(raw)
            if value is not None and (not value.is_finite() or value < 0):
                raise ValueError("Invalid per-share economic coefficient")
            fields[dst] = format(value, "f") if value is not None else None
        key = "|".join(["distribution", ex_date, record_date or "unknown"])
        result.append(row("distribution", security, key, ex_date, batch["observed_at"],
                          "baostock", batch["capture_sha256"],
                          dict(type="distribution", fields=fields, native_fields=native,
                               currency="CNY", source_status="operate_year_distribution",
                               cash_basis="gross_pre_tax_per_old_eligible_share")))
    return result, None


def dividend_requests(day, urgent, records):
    years = {day[:4]}
    if day[5:7] == "01":
        years.add(str(int(day[:4]) - 1))
    requests = {security: set(years) for security in urgent}
    for item in records:
        if item["kind"] == "distribution":
            fields = json.loads(item["body"])["fields"]
            if not fields.get("payment_date") and Decimal(fields.get("cash_per_share") or "0") > 0:
                requests.setdefault(item["security"], set()).add(item["effective_date"][:4])
    return requests


def collect_share_credits(records, http):
    """Only the source's explicitly labelled stock credit date establishes receipt."""
    from urllib.parse import urlencode
    from ashare_data.corporate_actions.sources import parse_sina_action_detail
    from ashare_data.providers.daily_sources import SourceUnavailable

    details, gaps, candidates = [], [], {}
    for item in records:
        if item["kind"] != "distribution" or item["source"] not in {"sina_actions", "baostock"}:
            continue
        fields = json.loads(item["body"])["fields"]
        if any(Decimal(fields.get(k) or "0") > 0 for k in ("bonus_share_ratio", "capitalization_share_ratio")):
            key = (item["security"], item["key"])
            if key not in candidates or (not candidates[key][1].get("announcement_date") and fields.get("announcement_date")):
                candidates[key] = (item, fields)
    for item, fields in candidates.values():
        sid = item["security"]
        try:
            if not fields.get("announcement_date"):
                gaps.append(dict(task="sina_action_detail", security=sid, state="share_credit_unreported",
                                 ex_date=item["effective_date"], reason="Implementation announcement date unavailable"))
                continue
            query = urlencode(dict(stockid=sid[:6], type=1, end_date=fields["announcement_date"]))
            raw, receipts = http.get("https://vip.stock.finance.sina.com.cn/corp/view/vISSUE_ShareBonusDetail.php?"
                                     + query, "https://finance.sina.com.cn/")
            [detail] = parse_sina_action_detail(raw, sid)["actions"]
            data = detail["fields"]
            if data["ex_date"] != fields["ex_date"] or data["record_date"] != fields.get("record_date"):
                raise ValueError("Action detail belongs to a different event")
            if not data["share_credit_date"] or not data["new_shares_tradable_date"]:
                gaps.append(dict(task="sina_action_detail", security=sid, state="share_settlement_date_unreported",
                                 ex_date=item["effective_date"]))
            receipt = receipts[-1]
            details.append(row("distribution", sid, item["key"], data["ex_date"], receipt["received_at"],
                               "sina_action_detail", receipt["sha256"], detail))
        except (SourceUnavailable, OSError) as exc:
            gaps.append(dict(task="sina_action_detail", security=sid, state="share_credit_fetch_failed",
                             ex_date=item["effective_date"], reason=str(exc)))
        except (ValueError, KeyError, ArithmeticError) as exc:
            gaps.append(dict(task="sina_action_detail", security=sid, state="share_credit_parse_failed",
                             ex_date=item["effective_date"], reason=str(exc)))
    return details, gaps


def collect_bao_distributions(updater, batch_root, day, securities):
    """Reuse dated receipts across retries; no login/API key; failures stay unresolved."""
    from ashare_data.providers.baostock_receipt.baostock_daily import DailySession
    from ashare_data.providers.cmes import native_security

    if not securities:
        return [], []
    updater = Path(updater)
    batch_root = Path(batch_root)
    config = updater / "CONFIG.json"
    if not config.is_file():
        return [], [dict(task="query_dividend_data", state="missing_baostock_config")]
    settings = json.loads(config.read_bytes())
    index_path = batch_root / "dividend-index.json"
    index = json.loads(index_path.read_bytes()) if index_path.is_file() else {}
    requests = securities if isinstance(securities, dict) else dividend_requests(day, securities, ())
    pending = [(s, y) for s in sorted(requests) for y in sorted(requests[s])
               if index.get(s + ":" + y, {}).get("status") != "ok"]
    gaps = []
    if pending:
        try:
            with DailySession(settings["sdk_path"], batch_root / "bao-dividends",
                              timeout=settings["timeout"],
                              quota_path=updater / "baostock-quota.sqlite3") as session:
                for security, year in pending:
                    capture = session.query("query_dividend_data",
                                            dict(code=native_security(security).lower(), year=year, yearType="operate"))
                    index[security + ":" + year] = {
                        k: capture[k] for k in ("capture_path", "capture_sha256", "status")
                    }
                    e.atomic(index_path, e.encoded(index))
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            gaps.append(dict(task="query_dividend_data", state="session_failed", reason=str(exc)))
    results = []
    for security in sorted(requests):
        for year in sorted(requests[security]):
            item = index.get(security + ":" + year)
            if not item:
                gaps.append(dict(task="query_dividend_data", security=security, state="not_attempted"))
                continue
            try:
                captured, gap = bao_distribution_rows(load_bao(item), security, year)
                results.extend(captured)
                if gap:
                    gaps.append(gap)
            except (InvalidOperation, KeyError, TypeError, ValueError) as exc:
                gaps.append(dict(task="query_dividend_data", security=security,
                                 state="invalid_response", reason=str(exc)))
    return results, gaps
