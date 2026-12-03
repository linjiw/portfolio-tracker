"""Dated evidence for the two Korean memory research tools."""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from html.parser import HTMLParser
from pathlib import Path

FUNDS = {"0193T0": "KODEX", "0195S0": "TIGER", "0192L0": "RISE"}
ETF_URL = "https://etfro.com/etf/{}"
CREDIT_FILE = Path(__file__).resolve().parents[1] / "data" / "memory_issue_credit.json"


def merge_rows(old, new):
    result = {row["date"]: dict(row) for row in old}
    for row in new:
        result.setdefault(row["date"], {}).update(row)
    return [result[d] for d in sorted(result)]


def parse_fund_page(page, code):
    def chart(name):
        tag = re.search(r'<script\b[^>]*\bdata-' + name + r'(?:=""|(?=[\s>]))[^>]*>(.*?)</script>', page, re.S)
        if not tag:
            raise ValueError(f"missing ETF {name} chart")
        return json.loads(tag[1])

    prices, flow = chart("series"), chart("flow")
    if prices["code"] != code or flow["nm"] != prices["nm"]:
        raise ValueError("ETF chart identity mismatch")

    def observations(chart_data, field):
        dates = [dt.datetime.strptime(str(d), "%Y%m%d").date().isoformat() for d in chart_data["d"]]
        if dates != sorted(set(dates)) or len(dates) != len(chart_data[field]):
            raise ValueError("ETF chart dates or values are misaligned")
        return zip(dates, chart_data[field])

    rows = {}
    for date, nav in observations(prices, "n"):
        if nav is not None and math.isfinite(nav) and nav > 0:
            rows[date] = {"date": date, "navKrw": nav}
    if not rows:
        raise ValueError("no usable ETF NAV observations")
    for date, value in observations(flow, "v"):
        if date in rows and value is not None and math.isfinite(value):
            rows[date]["estimatedNetFlowKrw"] = round(value * 100_000_000)
    # Summary figures roll on a different clock from the history chart.
    stamp = re.search(r'(\d{4}\.\d{2}\.\d{2}) 기준 순자산총액', page)
    units = re.search(r'>상장주식수</th>\s*<td[^>]*title="([\d,]+)주"', page)
    assets = re.search(r'>순자산총액</span>\s*<span[^>]*title="([\d,]+)원"', page)
    if stamp and units and assets:
        day = stamp[1].replace(".", "-")
        if day == max(rows):
            shares = int(units[1].replace(",", ""))
            aum = int(assets[1].replace(",", ""))
            if shares > 0 and aum > 0 and abs(aum / shares - rows[day]["navKrw"]) <= 0.02:
                rows[day].update(listedUnits=shares, netAssetsKrw=aum, unitsSourceUrl=ETF_URL.format(code))
    for tag in re.findall(r'<button\b[^>]*\bdata-hold="[^"]+"[^>]*>', page):
        attrs = dict(re.findall(r'(data-[\w-]+)="([^"]*)"', tag))
        if attrs.get("data-hold") != code or not attrs.get("data-asof"):
            continue
        date = dt.datetime.strptime(attrs["data-asof"], "%y.%m.%d").date().isoformat()
        if date in rows and "data-dx" in attrs and "data-px" in attrs:
            rows[date].update(derivativePctNav=int(attrs["data-dx"]), physicalPctNav=int(attrs["data-px"]))
    return list(rows.values())


def refresh_funds(cache, session, errors):
    funds = cache.setdefault("etfCapital", {})
    for code in FUNDS:
        try:
            response = session.get(ETF_URL.format(code), timeout=15)
            response.raise_for_status()
            rows = parse_fund_page(response.content.decode("utf-8"), code)
            funds[code] = merge_rows(funds.get(code, []), rows)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors[f"etfCapital:{code}"] = str(exc)


ISSUE_URL = "https://brudash.com/stock/{}/hist?sec=flows"
ISSUE_SHARE_FILE = CREDIT_FILE.with_name("memory_issue_credit_shares.json")


class _FlowTable(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.cells = []
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.cells = []
        if tag in {"td", "th"}:
            self.cell = []

    def handle_data(self, text):
        if self.cell is not None:
            self.cell.append(text)

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.cell is not None:
            self.cells.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.cells:
            self.rows.append(self.cells)


def refresh_issue_shares(cache, session, errors):
    balances = cache.setdefault("issueCreditShares", {})
    for code in ("005930", "000660"):
        try:
            response = session.get(ISSUE_URL.format(code), timeout=10)
            response.raise_for_status()
            table = _FlowTable()
            page = response.content.decode("utf-8")
            table.feed(page)
            if code not in page or ["날짜", "외국인", "기관", "개인", "융자잔고"] not in table.rows:
                raise ValueError("unrecognized issue credit table")
            rows = [{"date": dt.datetime.strptime(c[0], "%y/%m/%d").date().isoformat(),
                     "balanceShares": int(c[-1].replace(",", ""))}
                    for c in table.rows if len(c) == 5 and re.fullmatch(r"\d{2}/\d{2}/\d{2}", c[0])
                    and re.fullmatch(r"[\d,]+", c[-1])]
            if not rows:
                raise ValueError("no reported issue credit balances")
            balances[code] = merge_rows(balances.get(code, []), rows)
        except (OSError, ValueError) as exc:
            errors[f"issueCredit:{code}"] = str(exc)


def fund_rows(cache):
    seeds = json.loads(CREDIT_FILE.with_name("memory_etf_units.json").read_text())
    for code in FUNDS:
        history = [row for row in seeds if row["code"] == code]
        yield code, merge_rows(history, (cache.get("etfCapital") or {}).get(code, []))


def issue_share_rows(cache):
    for issue in json.loads(ISSUE_SHARE_FILE.read_text()):
        code = issue["code"]
        yield issue, merge_rows(issue["observations"], (cache.get("issueCreditShares") or {}).get(code, []))


def daily_evidence(cache, cutoff):
    """One record per observed day. Empty fields remain unknown in exports."""
    by_date = {}
    def put(date, field, value):
        if date <= cutoff and value is not None:
            by_date.setdefault(date, {"date": date})[field] = value
    for issue, rows in issue_share_rows(cache):
        for row in rows:
            put(row["date"], issue["code"] + "_margin_shares", row["balanceShares"])
    for code, rows in fund_rows(cache):
        for row in rows:
            for field in ("navKrw", "estimatedNetFlowKrw", "listedUnits", "netAssetsKrw", "derivativePctNav", "physicalPctNav", "unitsSourceUrl"):
                put(row["date"], code + "_" + field, row.get(field))
    for group, field in (("credit", "marginCreditTotalMillionKrw"), ("funds", "customerDepositMillionKrw"),
                         ("funds", "forcedLiquidationMillionKrw")):
        for row in (cache.get("kofiaLeverage") or {}).get(group, []):
            put(row["date"], field, row.get(field))
            put(row["date"], "marketSource", row.get("source") or "KOFIA FreeSIS")
    return [by_date[d] for d in sorted(by_date)]


def evidence_coverage(cache, cutoff):
    funds = []
    for code, all_rows in fund_rows(cache):
        name = FUNDS[code]
        series = [r for r in all_rows if r["date"] <= cutoff]
        navs = [r for r in series if r.get("navKrw") is not None]
        flows = [r for r in series if r.get("estimatedNetFlowKrw") is not None]
        balances = [r for r in series if r.get("listedUnits")]
        assets = [r for r in series if r.get("netAssetsKrw")]
        asset = assets[-1] if assets else {}
        latest = balances[-1] if balances else {}
        holdings = [r for r in series if r.get("derivativePctNav") is not None]
        basket = holdings[-1] if holdings else {}
        funds.append({"code": code, "name": name, "url": ETF_URL.format(code),
                      "navDays": len(navs), "flowDays": len(flows), "balanceDays": len(balances),
                      "firstNav": navs[0]["date"] if navs else None, "lastNav": navs[-1]["date"] if navs else None,
                      "firstFlow": flows[0]["date"] if flows else None, "lastFlow": flows[-1]["date"] if flows else None,
                      "latestNetFlowKrw": flows[-1]["estimatedNetFlowKrw"] if flows else None,
                      "balanceAsOf": latest.get("date"), "listedUnits": latest.get("listedUnits"),
                      "physicalPctNav": basket.get("physicalPctNav"), "derivativePctNav": basket.get("derivativePctNav"),
                      "holdingsAsOf": basket.get("date"), "netAssetsKrw": asset.get("netAssetsKrw"),
                      "assetDays": len(assets), "assetsAsOf": asset.get("date")})
    credit = [r for r in json.loads(CREDIT_FILE.read_text()) if r["date"] <= cutoff and r["publishedAt"] <= cutoff]
    shares = []
    for issue, history in issue_share_rows(cache):
        code = issue["code"]
        rows = [r for r in history if r["date"] <= cutoff]
        shares.append({"code": code, "url": issue["url"], "days": len(rows),
                       "refreshFailed": bool((cache.get("fetchErrors") or {}).get(f"issueCredit:{code}")), "first": rows[0]["date"] if rows else None,
                       "last": rows[-1]["date"] if rows else None, "latestShares": rows[-1]["balanceShares"] if rows else None})
    kofia = cache.get("kofiaLeverage") or {}
    credit_dates = {r["date"] for r in kofia.get("credit", []) if r["date"] <= cutoff and r.get("marginCreditTotalMillionKrw") is not None}
    fund_dates = {r["date"] for r in kofia.get("funds", []) if r["date"] <= cutoff and r.get("customerDepositMillionKrw") is not None}
    last = max(credit_dates & fund_dates, default=None)
    return {"asOf": cutoff, "funds": funds, "issueCredit": credit, "issueShares": shares,
            "marketDays": len(credit_dates & fund_dates),
            "marketSourceUrl": next((r.get("sourceUrl") or "https://freesis.kofia.or.kr/" for r in kofia.get("credit", []) if r["date"] == last), None),
            "marketSource": next((r.get("source") or "KOFIA FreeSIS" for r in kofia.get("credit", []) if r["date"] == last), None),
            "kofiaLastDate": last, "kofiaCurrent": bool(last and (dt.date.fromisoformat(cutoff) - dt.date.fromisoformat(last)).days <= 7),
            "signedDealerInventory": "unavailable", "grossEtfCreationsRedemptions": "unavailable", "swapExposure": "unavailable"}


MARKET_URL = "https://fnreport.com/market-funds"
MARKET_COLUMNS = ("거래 기준일", "투자자예탁금", "신용융자 잔고", "위탁매매 미수금", "반대매매",
                  "코스피 신용융자", "코스닥 신용융자", "미수금 대비 반대매매 비중")


def parse_market_funds(page):
    """Read rounded KOFIA republications, preserving absent fields and zero."""
    from html import unescape
    tables = re.findall(r'<table\b[^>]*class="funds-table"[^>]*>(.*?)</table>', page, re.S)
    if not tables:
        raise ValueError("missing KOFIA history table")
    rows = []
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', "".join(tables), re.S):
        cells = [unescape(re.sub(r'<[^>]+>', '', t)).strip()
                 for t in re.findall(r'<t[dh]\b[^>]*>(.*?)</t[dh]>', row, re.S)]
        rows.append(cells)
    if not rows or tuple(rows[0]) != MARKET_COLUMNS:
        raise ValueError("unrecognized KOFIA republication columns")
    credit, funds = [], []
    def millions(text):
        match = re.fullmatch(r'([\d,.]+)\s*(조|억)\s*원', text)
        if match:
            return round(float(match[1].replace(",", "")) * {"조": 1_000_000, "억": 100}[match[2]])
        return None
    for cells in rows[1:]:
        if tuple(cells) == MARKET_COLUMNS:
            continue
        if len(cells) != len(MARKET_COLUMNS):
            raise ValueError("incomplete market history row")
        date = dt.date.fromisoformat(cells[0]).isoformat()
        deposits, total, unsettled, forced, kospi, kosdaq = map(millions, cells[1:7])
        if not (total and deposits and kospi and kosdaq):
            continue
        if abs(kospi + kosdaq - total) > 20000:  # two-decimal trillion-KRW table
            raise ValueError(f"market credit split does not reconcile on {date}")
        source = {"date": date, "source": "KOFIA via Market Report (rounded)", "sourceUrl": MARKET_URL}
        credit.append({**source, "marginCreditTotalMillionKrw": total, "marginCreditKospiMillionKrw": kospi,
                       "marginCreditKosdaqMillionKrw": kosdaq})
        ratio = re.fullmatch(r'([\d.]+)%', cells[7])
        funds.append({**source, "customerDepositMillionKrw": deposits, "forcedLiquidationMillionKrw": forced,
                      "uncollectedReceivableMillionKrw": unsettled, "forcedLiquidationRatioPct": float(ratio[1]) if ratio else None})
    if not credit:
        raise ValueError("no usable market observations")
    return {"credit": credit, "funds": funds}


def refresh_market_history(cache, session, errors):
    try:
        response = session.get(MARKET_URL, timeout=12)
        response.raise_for_status()
        published = parse_market_funds(response.content.decode("utf-8"))
    except (ValueError, OSError) as exc:
        errors["kofiaRepublication"] = str(exc)
        return
    official = cache.setdefault("kofiaLeverage", {})
    for key, rounded in published.items():
        prior = official.get(key, [])
        primary_dates = {row["date"] for row in prior if not row.get("sourceUrl")}
        official[key] = merge_rows(prior, [row for row in rounded if row["date"] not in primary_dates])


def report_lines(coverage):
    if not coverage:
        return []
    rows = ["", "## Observed leverage and inventory coverage", "",
            f"Market margin and deposits cover {coverage['marketDays']} dates through {coverage.get('kofiaLastDate') or '—'}. Latest source: {coverage.get('marketSource') or '—'}.", "",
            "| Fund | NAV dates | Net-flow dates | Units dates / assets dates | Latest balance |",
            "| --- | ---: | ---: | ---: | --- |"]
    for f in coverage["funds"]:
        rows.append(f"| [{f['name']}]({f['url']}) | {f['navDays']} | {f['flowDays']} | {f['balanceDays']} / {f['assetDays']} | {f['balanceAsOf'] or '—'} |")
    rows.append("")
    for issue in coverage["issueShares"]:
        rows.append(f"- [{issue['code']}]({issue['url']}) has {issue['days']} margin-share observations through {issue['last'] or '—'}.")
    rows.extend(["", f"Stock-specific KRW balances were independently reported for {len(coverage['issueCredit'])} dates. "
                 "Gross creations and redemptions, swap-level exposures and signed dealer positions remain unavailable."])
    return rows
