"""Dated quarterly statements and filing references for the current held companies."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from math import isfinite
from urllib.parse import quote, urlparse


def quarterly_metrics(frame, cutoff: date) -> dict:
    if frame.empty or "Total Revenue" not in frame.index:
        return {}

    def value(key, column):
        if key not in frame.index:
            return None
        try:
            number = float(frame.at[key, column])
        except (TypeError, ValueError):
            return None
        return number if isfinite(number) else None

    periods = sorted((p for p in frame if p.date() <= cutoff
                      and value("Total Revenue", p) is not None), reverse=True)
    if not periods:
        return {}
    latest = periods[0]
    prior = next((p for p in periods if 350 <= (latest - p).days <= 380), None)
    revenue = value("Total Revenue", latest)
    operating = value("Operating Income", latest)
    comparable = value("Total Revenue", prior) if prior is not None else None
    return {
        "periodEnd": latest.date().isoformat(), "revenue": revenue,
        "operatingIncome": operating, "netIncome": value("Net Income", latest),
        "operatingMarginPct": 100 * operating / revenue if operating is not None and revenue else None,
        "priorYearPeriodEnd": prior.date().isoformat() if prior is not None else None,
        "priorYearRevenue": comparable,
        "revenueYoYPct": 100 * (revenue / comparable - 1) if comparable else None,
    }


def latest_filing(filings, cutoff: date) -> dict:
    candidates = []
    for item in filings or []:
        form = item.get("type")
        if form not in {"10-Q", "10-K", "20-F", "6-K", "40-F", "8-K", "424B4"}:
            continue
        try:
            published = date.fromisoformat(str(item.get("date"))[:10])
        except ValueError:
            continue
        exhibit = (item.get("exhibits") or {}).get(form)
        url = exhibit if isinstance(exhibit, str) else item.get("edgarUrl")
        if published <= cutoff and url and urlparse(url).scheme == "https":
            candidates.append({"date": published.isoformat(), "form": form, "url": url})
    return max(candidates, key=lambda item: item["date"], default={})


def reported_quarters(rows, cutoff: date):
    """Use published fiscal quarters and compare the same period and currency."""
    valid = []
    for row in rows if isinstance(rows, list) else []:
        try:
            end = date.fromisoformat(str(row.get("date")))
            filed = date.fromisoformat(str(row.get("filingDate"))[:10])
            revenue = float(row["revenue"])
        except (TypeError, ValueError, KeyError):
            continue
        if (end <= filed <= cutoff and isfinite(revenue) and row.get("period") in
                {"Q1", "Q2", "Q3", "Q4"}):
            valid.append(row)
    if not valid:
        return {}
    latest = max(valid, key=lambda row: row["date"])
    prior = next((row for row in valid if row["period"] == latest["period"]
                  and row.get("reportedCurrency") == latest.get("reportedCurrency")
                  and 350 <= (date.fromisoformat(latest["date"]) - date.fromisoformat(row["date"])).days <= 380), None)
    revenue = latest["revenue"]
    operating = latest.get("operatingIncome")
    comparable = prior.get("revenue") if prior else None
    cik = str(latest.get("cik") or "")
    issuer_url = f"https://www.sec.gov/edgar/browse/?CIK={cik}" if cik.isdigit() else None
    return {"periodEnd": latest["date"], "published": latest["filingDate"][:10],
            "revenue": revenue, "operatingIncome": operating, "netIncome": latest.get("netIncome"),
            "operatingMarginPct": 100 * operating / revenue if operating is not None and revenue else None,
            "currency": latest.get("reportedCurrency"), "statementSource": "FMP",
            "statementUrl": issuer_url, "priorYearPeriodEnd": prior["date"] if prior else None,
            "priorYearRevenue": comparable, "revenueYoYPct": 100 * (revenue / comparable - 1) if comparable else None}


def enrich_reported_quarters(rows, cutoff):
    try:
        from scripts import financial_status_score as finance
    except ModuleNotFoundError:
        import financial_status_score as finance

    key = finance.load_api_key(finance.DEFAULT_CONFIG)
    if not key:
        return
    client = finance.FmpClient(key, finance.CACHE_PATH, refresh_cache=True)
    for row in rows:
        symbol = row["ticker"]
        # FMP entitlements can differ by symbol on the same quarterly endpoint.
        # Keep the client-wide 401/403/429 backoff across the whole run.
        client.fmp_blocked_endpoints.discard("income-statement")
        client.fmp_blocked_endpoints.discard("sec-filings-search/symbol")
        statements, _ = client.get("income-statement", {"symbol": symbol, "period": "quarter", "limit": 5})
        update = reported_quarters(statements, cutoff)
        if update and update["periodEnd"][:7] >= (row.get("periodEnd") or "")[:7]:
            row.update(update)
            published = date.fromisoformat(row["published"])
            start, end = published - timedelta(days=3), min(cutoff, published + timedelta(days=5))
        else:
            start, end = cutoff - timedelta(days=30), cutoff
        entries, _ = client.get("sec-filings-search/symbol", {"symbol": symbol, "limit": 12,
                                "from": start.isoformat(), "to": end.isoformat()})
        filings = [{"type": item.get("formType"), "date": item.get("filingDate"),
                    "edgarUrl": item.get("finalLink") or item.get("link")}
                   for item in entries] if isinstance(entries, list) else []
        filing = latest_filing(filings, cutoff)
        previous = row.get("filing") or {}
        if filing and filing["date"] >= previous.get("date", ""):
            row["filing"] = filing


def collect_reports(tickers, cutoff: date) -> dict:
    import yfinance as yf

    def fetch(symbol):
        stock = yf.Ticker(symbol)
        row = {"ticker": symbol, "statementSource": "Yahoo Finance", "statementUrl": f"https://finance.yahoo.com/quote/{quote(symbol)}/financials/"}
        try:
            row.update(quarterly_metrics(stock.quarterly_income_stmt, cutoff))
        except Exception as exc:
            row["statementError"] = type(exc).__name__
        if row.get("periodEnd"):
            try:
                row["currency"] = stock.get_info().get("financialCurrency")
            except Exception:
                row["currency"] = None
        try:
            row["filing"] = latest_filing(stock.sec_filings, cutoff)
        except Exception as exc:
            row["filingError"] = type(exc).__name__
        return row

    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(fetch, sorted(tickers)))
    enrich_reported_quarters(rows, cutoff)
    covered = sum(bool(r.get("periodEnd")) for r in rows)
    if not covered:
        raise ValueError("no held-company statements returned; prior artifact preserved")
    return {"asOf": cutoff.isoformat(), "companies": rows, "statementCount": covered,
            "filingCount": sum(bool(r.get("filing")) for r in rows)}
