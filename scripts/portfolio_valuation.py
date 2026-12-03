#!/usr/bin/env python3
"""Build a draft, screen-grade valuation layer for held non-option securities.

The artifact deliberately separates issuer-reported research, normalized
fundamental screens, third-party analyst estimates, and mechanical price
calculations.  It is research-only: consensus targets and technical levels are
not presented as an internally modelled fundamental fair value.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

try:
    from scripts.artifact_io import atomic_write_json
    from scripts.dashboard_payload import read_dashboard_payload
except ModuleNotFoundError:  # direct ``python scripts/portfolio_valuation.py``
    from artifact_io import atomic_write_json
    from dashboard_payload import read_dashboard_payload


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DASHBOARD = ROOT / "output" / "portfolio_dashboard.html"
DEFAULT_FINANCIAL_STATUS = ROOT / "output" / "financial_status.json"
DEFAULT_PRICES = ROOT / "output" / "prices_cache.json"
DEFAULT_OHLC = ROOT / "output" / "ohlc_cache.json"
DEFAULT_DEEP_DIVES = ROOT / "output" / "company_deep_dives.json"
DEFAULT_FUND_RESEARCH = ROOT / "data" / "fund_research.json"
DEFAULT_OUTPUT = ROOT / "output" / "portfolio_valuation.json"

SCHEMA_VERSION = 1
MIN_ANALYST_COVERAGE = 3
BUY_MARGIN_BY_QUALITY = {"high": 0.15, "medium": 0.20, "low": 0.25}
BULL_DISCOUNT = 0.10
SCENARIO_ORDER = ("bear", "base", "bull")
FUND_ASSET_CLASSES = {"宽基指数ETF", "主题ETF", "杠杆", "目标日期基金", "基金", "ETF"}
FUND_NAME_HINTS = (
    " ETF", "EXCHANGE-TRADED", "INDEX FUND", "INDEX FUNDS", "INVESCO QQQ",
    "VANGUARD INDEX", "VANGUARD TARGET", "PROSHARES", "ROUNDHILL T-REX",
    "ETF OPPORTUNITIES",
)
PRIVATE_NAME_HINTS = (
    "SPACE EXPLORATION TECHNOLOGIES", "SPACE EXPL TECHNOLOGIES",
    "PRIVATE COMPANY", "PRIVATE SHARES",
)
SPECIAL_NAME_HINTS = (
    "ACQUISITION CORP", "CAPITAL CORP", "CAP CORP", "BLANK CHECK", " SPAC",
)

AnalystFetcher = Callable[[str, str], Mapping[str, Any]]


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant {value}")


def _load_json(path: str | Path, *, required: bool = False) -> dict[str, Any]:
    source = Path(path)
    if not source.exists():
        if required:
            raise FileNotFoundError(source)
        return {}
    payload = json.loads(source.read_text(encoding="utf-8"), parse_constant=_reject_constant)
    if not isinstance(payload, dict):
        raise ValueError(f"{source} must contain a JSON object")
    return payload


def _date(value: Any, field: str) -> dt.date:
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)")
    try:
        parsed = dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)")
    return parsed


def _utc_timestamp(value: Any, field: str) -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be an ISO timestamp in UTC")
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO timestamp in UTC") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != dt.timedelta(0):
        raise ValueError(f"{field} must be an ISO timestamp in UTC")
    return parsed


def _now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _number(value: Any, *, positive: bool = False) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(result) or (positive and result <= 0):
        return None
    return result


def _money(value: Any) -> float | None:
    number = _number(value)
    return round(number, 2) if number is not None else None


def _percent(value: Any) -> float | None:
    number = _number(value)
    return round(number, 1) if number is not None else None


def _finite_tree(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite_tree(item) for item in value.values())
    if isinstance(value, list):
        return all(_finite_tree(item) for item in value)
    return True


def _series_rows(series: Any, as_of: dt.date) -> list[tuple[dt.date, float]]:
    rows: list[tuple[dt.date, float]] = []
    values: Iterable[Any]
    if isinstance(series, dict):
        values = series.items()
    elif isinstance(series, list):
        values = series
    else:
        return rows
    for item in values:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        raw_day, raw_value = item
        try:
            day = dt.date.fromisoformat(str(raw_day))
        except ValueError:
            continue
        value = _number(raw_value, positive=True)
        if value is not None and day <= as_of:
            rows.append((day, value))
    rows.sort(key=lambda item: item[0])
    return rows


def _ema(values: list[float], span: int) -> float | None:
    if len(values) < span:
        return None
    alpha = 2.0 / (span + 1.0)
    average = sum(values[:span]) / span
    for value in values[span:]:
        average = alpha * value + (1.0 - alpha) * average
    return average


def _atr14(ohlc: Any, as_of: dt.date) -> tuple[float | None, str, int]:
    if not isinstance(ohlc, dict):
        return None, "unavailable_no_ohlc", 0
    rows: list[tuple[dt.date, float, float, float]] = []
    for raw_day, bar in ohlc.items():
        if not isinstance(bar, dict):
            continue
        try:
            day = dt.date.fromisoformat(str(raw_day))
        except ValueError:
            continue
        high = _number(bar.get("high"), positive=True)
        low = _number(bar.get("low"), positive=True)
        close = _number(bar.get("close"), positive=True)
        if day <= as_of and high is not None and low is not None and close is not None and low <= high:
            rows.append((day, high, low, close))
    rows.sort(key=lambda item: item[0])
    if len(rows) < 15:
        return None, "unavailable_insufficient_ohlc", len(rows)
    true_ranges: list[float] = []
    previous_close: float | None = None
    for _, high, low, close in rows:
        true_range = high - low
        if previous_close is not None:
            true_range = max(true_range, abs(high - previous_close), abs(low - previous_close))
        true_ranges.append(true_range)
        previous_close = close
    atr = sum(true_ranges[:14]) / 14.0
    for value in true_ranges[14:]:
        atr = (atr * 13.0 + value) / 14.0
    return round(atr, 2), "available_wilder_14_session", len(rows)


def calculate_technicals(
    symbol: str,
    prices_cache: Mapping[str, Any],
    ohlc_cache: Mapping[str, Any],
    *,
    as_of: str,
) -> dict[str, Any]:
    """Calculate only indicators supported by the supplied price artifacts."""
    end = _date(as_of, "technical asOf")
    rows = _series_rows(prices_cache.get(symbol), end)
    values = [value for _, value in rows]
    cutoff = end - dt.timedelta(weeks=52)
    trailing = [(day, value) for day, value in rows if day >= cutoff]
    atr, atr_status, ohlc_count = _atr14(ohlc_cache.get(symbol), end)
    range_52w: dict[str, Any]
    if trailing:
        observations = [value for _, value in trailing]
        complete = rows[0][0] <= cutoff
        range_52w = {
            "low": _money(min(observations)),
            "high": _money(max(observations)),
            "windowStart": cutoff.isoformat(),
            "windowEnd": trailing[-1][0].isoformat(),
            "observationCount": len(trailing),
            "status": "complete" if complete else "partial_history",
        }
    else:
        range_52w = {
            "low": None,
            "high": None,
            "windowStart": cutoff.isoformat(),
            "windowEnd": None,
            "observationCount": 0,
            "status": "unavailable",
        }
    return {
        "asOf": rows[-1][0].isoformat() if rows else None,
        "source": "output/prices_cache.json",
        "observationCount": len(rows),
        "lastClose": _money(values[-1]) if values else None,
        "ema21": _money(_ema(values, 21)),
        "ema50": _money(_ema(values, 50)),
        "ema200": _money(_ema(values, 200)),
        "atr14": atr,
        "atr14Status": atr_status,
        "atr14Source": "output/ohlc_cache.json" if atr is not None else None,
        "ohlcObservationCount": ohlc_count,
        "range52Week": range_52w,
    }


def _technical_context(technicals: Mapping[str, Any], spot: float | None) -> dict[str, Any]:
    relations: dict[str, str | None] = {}
    for key in ("ema21", "ema50", "ema200"):
        value = _number(technicals.get(key), positive=True)
        if value is None or spot is None:
            relations[key] = None
        elif abs(spot - value) < 0.005:
            relations[key] = "at"
        else:
            relations[key] = "above" if spot > value else "below"
    return {
        "spotRelations": relations,
        "ema21": technicals.get("ema21"),
        "ema50": technicals.get("ema50"),
        "ema200": technicals.get("ema200"),
        "atr14": technicals.get("atr14"),
        "range52Week": technicals.get("range52Week"),
        "note": "Technical levels are context only and are not fundamental fair value.",
    }


def fetch_yahoo_analyst_targets(symbol: str, fetched_at: str) -> Mapping[str, Any]:
    """Fetch Yahoo's target packet without filling any absent target fields."""
    try:
        import yfinance as yf
    except ModuleNotFoundError as exc:  # pragma: no cover - dependency is declared
        return {"status": "error", "error": f"yfinance unavailable: {exc}"}
    errors: list[str] = []
    try:
        ticker = yf.Ticker(symbol)
        try:
            targets = ticker.get_analyst_price_targets() or {}
        except Exception as exc:  # network/provider failure is a normal downgrade path
            targets = {}
            errors.append(f"analyst_price_targets {type(exc).__name__}: {str(exc)[:120]}")
        try:
            info = ticker.get_info() or {}
        except Exception as exc:
            info = {}
            errors.append(f"info {type(exc).__name__}: {str(exc)[:120]}")
    except Exception as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    if not isinstance(targets, Mapping):
        targets = {}
    if not isinstance(info, Mapping):
        info = {}
    return {
        "status": "fresh" if not errors else "partial",
        "source": "Yahoo Finance analyst_price_targets",
        "asOf": fetched_at[:10],
        "fetchedAt": fetched_at,
        "current": targets.get("current", info.get("currentPrice")),
        "low": targets.get("low", info.get("targetLowPrice")),
        "median": targets.get("median", info.get("targetMedianPrice")),
        "high": targets.get("high", info.get("targetHighPrice")),
        "coverage": info.get("numberOfAnalystOpinions"),
        "errors": errors,
    }


def normalize_analyst_estimates(raw: Mapping[str, Any] | None, *, fetched_at: str) -> dict[str, Any]:
    raw = raw if isinstance(raw, Mapping) else {}
    aliases = {
        "current": ("current", "currentPrice"),
        "low": ("low", "targetLowPrice"),
        "median": ("median", "targetMedianPrice"),
        "high": ("high", "targetHighPrice"),
    }
    values: dict[str, float | None] = {}
    for label, keys in aliases.items():
        candidate = next((raw.get(key) for key in keys if raw.get(key) is not None), None)
        values[label] = _money(_number(candidate, positive=True))
    coverage_value = _number(raw.get("coverage"))
    coverage = int(coverage_value) if coverage_value is not None and coverage_value >= 0 and coverage_value.is_integer() else None
    limitations: list[str] = []
    targets_present = all(values[key] is not None for key in ("current", "low", "median", "high"))
    ordered = bool(
        targets_present
        and values["low"] <= values["median"] <= values["high"]  # type: ignore[operator]
    )
    if targets_present and not ordered:
        limitations.append("Provider targets failed low <= median <= high validation and were discarded.")
        values["low"] = values["median"] = values["high"] = None
    if not targets_present:
        limitations.append("Yahoo did not provide a complete current/low/median/high target packet.")
        # Partial target sets are not useful for an ordered Bear/Base/Bull
        # screen.  Keeping only some endpoints would invite downstream code to
        # fill a gap, so discard the complete target triplet together.
        values["low"] = values["median"] = values["high"] = None
    if coverage is None:
        limitations.append("Yahoo analyst coverage count is unavailable.")
    elif coverage < MIN_ANALYST_COVERAGE:
        limitations.append(f"Coverage is below the {MIN_ANALYST_COVERAGE}-analyst scenario threshold.")
    errors = raw.get("errors")
    if isinstance(errors, list):
        limitations.extend(str(item) for item in errors if item)
    if raw.get("error"):
        limitations.append(str(raw["error"]))
    usable = ordered and coverage is not None and coverage >= MIN_ANALYST_COVERAGE
    return {
        "source": str(raw.get("source") or "Yahoo Finance analyst_price_targets"),
        "sourceType": "third_party_consensus_estimate",
        "asOf": str(raw.get("asOf") or fetched_at[:10]),
        "fetchedAt": str(raw.get("fetchedAt") or fetched_at),
        "coverage": coverage,
        **values,
        "validationStatus": "usable" if usable else "insufficient_or_invalid",
        "usableForScenarios": usable,
        "limitations": limitations,
        "providerTargetVintageDisclosed": False,
    }


def _fund_map(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    rows = payload.get("funds")
    if not isinstance(rows, list):
        return {}
    return {
        str(row.get("ticker")): row
        for row in rows
        if isinstance(row, dict) and row.get("ticker")
    }


def _financial_maps(payload: Mapping[str, Any]) -> tuple[dict[str, dict], dict[str, dict]]:
    scores = payload.get("scores")
    omitted = payload.get("omitted")
    score_map = {
        str(row.get("ticker")): row
        for row in scores if isinstance(row, dict) and row.get("ticker")
    } if isinstance(scores, list) else {}
    omitted_map = {
        str(row.get("ticker")): row
        for row in omitted if isinstance(row, dict) and row.get("ticker")
    } if isinstance(omitted, list) else {}
    return score_map, omitted_map


def _latest_cached_price(prices_cache: Mapping[str, Any], symbol: str, as_of: str) -> tuple[float | None, str | None]:
    rows = _series_rows(prices_cache.get(symbol), _date(as_of, "price lookup asOf"))
    return (_money(rows[-1][1]), rows[-1][0].isoformat()) if rows else (None, None)


def held_security_rows(
    dashboard: Mapping[str, Any],
    financial_status: Mapping[str, Any],
    prices_cache: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select the newest complete held-security inventory available locally."""
    summary = dashboard.get("summary") if isinstance(dashboard.get("summary"), dict) else {}
    dashboard_date = str(summary.get("priceAsOf") or "")
    if dashboard_date:
        _date(dashboard_date, "dashboard.summary.priceAsOf")
    dashboard_rows = {
        str(row.get("sym")): dict(row, _holdingSource="dashboard", _priceAsOf=dashboard_date)
        for row in dashboard.get("stocks", [])
        if isinstance(row, dict) and row.get("held") and row.get("sym")
    }
    score_map, omitted_map = _financial_maps(financial_status)
    portfolio_as_of = financial_status.get("portfolioAsOf")
    financial_date = str(portfolio_as_of.get("priceAsOf") or "") if isinstance(portfolio_as_of, dict) else ""
    selection = financial_status.get("selection")
    selection_complete = bool(
        isinstance(selection, dict)
        and selection.get("mode") == "all-held"
        and _number(selection.get("selectedPortfolioWeightPct")) is not None
        and float(selection["selectedPortfolioWeightPct"]) >= 99.0
    )
    use_financial_inventory = False
    if financial_date and selection_complete and (score_map or omitted_map):
        _date(financial_date, "financial_status.portfolioAsOf.priceAsOf")
        use_financial_inventory = not dashboard_date or financial_date >= dashboard_date
    if not use_financial_inventory:
        rows = sorted(dashboard_rows.values(), key=lambda row: str(row.get("sym")))
        return rows, {
            "source": "dashboard",
            "priceAsOf": dashboard_date or None,
            "supplementedFromFinancialStatus": False,
        }

    rows: dict[str, dict[str, Any]] = {}
    # Omitted rows are authoritative for funds, including the broker-only
    # target-date vehicle.  They also prevent a stale duplicate score row.
    for ticker, row in {**score_map, **omitted_map}.items():
        dashboard_row = dashboard_rows.get(ticker, {})
        shares = _number(row.get("shares"), positive=True)
        if shares is None:
            shares = _number(dashboard_row.get("shares"), positive=True)
        spot, spot_date = _latest_cached_price(prices_cache, ticker, financial_date)
        value = _number(row.get("value"))
        if ticker in score_map and ticker not in omitted_map and shares and value is not None:
            spot = _money(value / shares)
            spot_date = financial_date
        rows[ticker] = {
            **dashboard_row,
            "sym": ticker,
            "name": row.get("name") or row.get("portfolioName") or dashboard_row.get("name") or ticker,
            "assetClass": row.get("assetClass") or dashboard_row.get("assetClass"),
            "held": True,
            "shares": shares,
            "value": _money(value),
            "curPrice": spot,
            "portfolioWeightPct": _percent(row.get("portfolioWeightPct")),
            "_holdingSource": "output/financial_status.json",
            "_priceAsOf": spot_date or financial_date,
        }
    return [rows[ticker] for ticker in sorted(rows)], {
        "source": "output/financial_status.json portfolioAsOf",
        "priceAsOf": financial_date,
        "supplementedFromFinancialStatus": True,
        "dashboardPriceAsOf": dashboard_date or None,
    }


def _classification(row: Mapping[str, Any], fund: Mapping[str, Any] | None, as_of: str) -> str:
    if fund is not None:
        return "fund"
    asset_class = str(row.get("assetClass") or "")
    name = str(row.get("name") or "").upper()
    if asset_class in FUND_ASSET_CLASSES or any(hint in f" {name}" for hint in FUND_NAME_HINTS):
        return "fund"
    # The listed Class A shares began trading on June 12, 2026. Earlier
    # SpaceX interests and explicitly private positions retain their own gate.
    if (row.get("sym") == "SPCX" and as_of >= "2026-06-12"
            and "PRIVATE" not in name and any(name.startswith(prefix) for prefix in
            ("SPACE EXPLORATION TECHNOLOGIES", "SPACE EXPL TECHNOLOGIES"))):
        return "operating_company"
    if any(hint in name for hint in PRIVATE_NAME_HINTS):
        return "private_security"
    if any(hint in name for hint in SPECIAL_NAME_HINTS):
        return "special_situation"
    return "operating_company"


def _official_facts(company: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(company, Mapping):
        return {
            "available": False,
            "sourceType": "issuer_reported_fact",
            "sourceArtifact": "output/company_deep_dives.json",
            "latestReportedPeriod": None,
            "facts": [],
        }
    snapshots = company.get("financialSnapshots")
    reported = [row for row in snapshots if isinstance(row, dict) and row.get("kind") == "reported"] if isinstance(snapshots, list) else []
    latest = reported[-1] if reported else None
    facts: list[dict[str, Any]] = []
    if latest:
        metrics = latest.get("metrics")
        for metric in metrics if isinstance(metrics, list) else []:
            if not isinstance(metric, dict):
                continue
            metric_id = str(metric.get("id") or "")
            value = metric.get("value")
            if "health_score" in metric_id or _number(value) is None:
                continue
            facts.append({
                "label": metric.get("label"),
                "value": value,
                "unit": metric.get("unit"),
            })
            if len(facts) == 8:
                break
    return {
        "available": bool(latest),
        "sourceType": "issuer_reported_fact",
        "sourceArtifact": "output/company_deep_dives.json",
        "researchAsOf": company.get("researchAsOf"),
        "latestReportedPeriod": latest.get("period") if latest else None,
        "latestReportedLabel": latest.get("label") if latest else None,
        "facts": facts,
        "isAnalystEstimate": False,
    }


def _financial_screen(row: Mapping[str, Any] | None, artifact: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {
            "available": False,
            "sourceType": "normalized_fundamental_screen",
            "sourceArtifact": "output/financial_status.json",
        }
    metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
    return {
        "available": True,
        "sourceType": "normalized_fundamental_screen",
        "sourceArtifact": "output/financial_status.json",
        "asOf": artifact.get("asOfDate"),
        "finalScore": _percent(row.get("finalScore")),
        "financialStatusScore": _percent(row.get("financialStatusScore")),
        "dataConfidenceScore": _percent(row.get("dataConfidenceScore")),
        "gate": row.get("gate"),
        "components": {
            key: _percent(value)
            for key, value in (row.get("components") or {}).items()
            if key in {"profitability", "balanceSheet", "cashFlow", "growth", "valuation", "dataConfidence"}
        },
        "valuationMetrics": {
            key: _number(metrics.get(key))
            for key in (
                "priceToEarningsTTM", "evToEBITDATTM", "priceToSalesTTM",
                "priceToFreeCashFlowTTM", "freeCashFlowYieldTTM", "pegRatioTTM",
            )
        },
        "isAnalystEstimate": False,
    }


def _deep_dive_map(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    companies = payload.get("companies")
    for row in companies if isinstance(companies, list) else []:
        if not isinstance(row, dict):
            continue
        symbols = [row.get("ticker"), *(row.get("aliases") or [])]
        for symbol in symbols:
            if isinstance(symbol, str) and symbol:
                result[symbol.upper()] = row
    return result


def _quality_for_analyst(coverage: int, financial: Mapping[str, Any]) -> dict[str, Any]:
    if coverage >= 10:
        level = "high"
    elif coverage >= 5:
        level = "medium"
    else:
        level = "low"
    reasons = [f"Yahoo coverage is {coverage} analysts."]
    confidence = _number(financial.get("dataConfidenceScore")) if financial.get("available") else None
    if confidence is None:
        level = "low"
        reasons.append("No normalized fundamental data-confidence score; quality capped at low.")
    elif confidence < 50:
        level = "low"
        reasons.append(f"Fundamental data confidence is {confidence:.0f}/100; quality capped at low.")
    elif confidence < 70 and level == "high":
        level = "medium"
        reasons.append(f"Fundamental data confidence is {confidence:.0f}/100; quality capped at medium.")
    else:
        reasons.append(f"Fundamental data confidence is {confidence:.0f}/100.")
    return {
        "level": level,
        "analystCoverage": coverage,
        "fundamentalDataConfidenceScore": _percent(confidence),
        "buyMarginOfSafetyPct": BUY_MARGIN_BY_QUALITY[level] * 100,
        "reasons": reasons,
    }


def _fallback_quality(method: str, technicals: Mapping[str, Any]) -> dict[str, Any]:
    if method == "unsupported":
        level = "insufficient"
    elif method == "NAV-only":
        level = "low"
    else:
        level = "medium" if technicals.get("ema200") is not None else "low"
    return {
        "level": level,
        "analystCoverage": None,
        "fundamentalDataConfidenceScore": None,
        "buyMarginOfSafetyPct": None,
        "reasons": [f"{method} output does not support a fundamental target range."],
    }


def _scenario_rationale(case: str, coverage: int, financial: Mapping[str, Any]) -> str:
    anchor = {"bear": "low", "base": "median", "bull": "high"}[case]
    score = financial.get("financialStatusScore")
    valuation = (financial.get("components") or {}).get("valuation") if isinstance(financial.get("components"), dict) else None
    context = []
    if score is not None:
        context.append(f"fundamental screen {score}/100")
    if valuation is not None:
        context.append(f"valuation component {valuation}/100")
    suffix = f" Context: {', '.join(context)}." if context else ""
    return (
        f"Uses Yahoo's {anchor} analyst target as the {case} anchor with coverage of "
        f"{coverage}; no target is interpolated or extrapolated.{suffix}"
    )


def _analyst_scenarios(
    estimates: Mapping[str, Any],
    financial: Mapping[str, Any],
    spot: float | None,
) -> list[dict[str, Any]]:
    coverage = int(estimates["coverage"])
    source = estimates["source"]
    scenarios: list[dict[str, Any]] = []
    for case, anchor in (("bear", "low"), ("base", "median"), ("bull", "high")):
        value = float(estimates[anchor])
        upside = ((value / spot) - 1.0) * 100.0 if spot else None
        scenarios.append({
            "case": case,
            "label": case.title(),
            "value": _money(value),
            "currency": "USD",
            "anchorField": anchor,
            "source": source,
            "sourceType": "third_party_consensus_estimate",
            "coverage": coverage,
            "upsideFromSpotPct": _percent(upside),
            "horizon": "12-18 months portfolio planning horizon; provider target horizon is not disclosed",
            "rationale": _scenario_rationale(case, coverage, financial),
        })
    return scenarios


def _analyst_zones(
    estimates: Mapping[str, Any],
    quality: Mapping[str, Any],
    technicals: Mapping[str, Any],
    spot: float | None,
) -> dict[str, Any]:
    bear = float(estimates["low"])
    base = float(estimates["median"])
    bull = float(estimates["high"])
    margin = BUY_MARGIN_BY_QUALITY[str(quality["level"])]
    buy_ceiling = base * (1.0 - margin)
    buy_low = min(bear, buy_ceiling)
    trim_high = max(base, bull * (1.0 - BULL_DISCOUNT))
    context = _technical_context(technicals, spot)
    return {
        "buy": {
            "low": _money(buy_low),
            "high": _money(buy_ceiling),
            "currency": "USD",
            "baseAnchor": _money(base),
            "marginOfSafetyPct": margin * 100,
            "sourceType": "mechanical_derivation_from_analyst_estimates",
            "rationale": (
                f"Upper bound is the Yahoo median target less a {margin * 100:.0f}% "
                f"{quality['level']}-quality margin of safety; lower bound is the lesser "
                "of that ceiling and Yahoo's low target."
            ),
            "technicalContext": context,
        },
        "trim": {
            "low": _money(base),
            "high": _money(trim_high),
            "currency": "USD",
            "baseAnchor": _money(base),
            "bullAnchor": _money(bull),
            "bullDiscountPct": BULL_DISCOUNT * 100,
            "sourceType": "mechanical_derivation_from_analyst_estimates",
            "rationale": (
                "Begins at the Yahoo median target and ends at the greater of Base or "
                f"Yahoo's high target discounted {BULL_DISCOUNT * 100:.0f}%."
            ),
            "technicalContext": context,
        },
    }


def _empty_zones() -> dict[str, None]:
    return {"buy": None, "trim": None}


def build_security_valuation(
    row: Mapping[str, Any],
    *,
    as_of: str,
    generated_at: str,
    prices_cache: Mapping[str, Any],
    ohlc_cache: Mapping[str, Any],
    financial_row: Mapping[str, Any] | None,
    financial_artifact: Mapping[str, Any],
    company: Mapping[str, Any] | None,
    fund: Mapping[str, Any] | None,
    allow_network: bool,
    analyst_fetcher: AnalystFetcher,
) -> dict[str, Any]:
    ticker = str(row.get("sym") or "").strip().upper()
    if not ticker:
        raise ValueError("held security is missing sym")
    classification = _classification(row, fund, as_of)
    price_as_of = str(row.get("_priceAsOf") or "") or None
    spot_value = _money(_number(row.get("curPrice"), positive=True))
    spot_source = "portfolio holding snapshot"
    public_ticker: str | None = ticker
    limitations: list[str] = []

    broker_nav = fund.get("brokerNav") if isinstance(fund, Mapping) and isinstance(fund.get("brokerNav"), dict) else None
    if broker_nav and (not price_as_of or broker_nav.get("asOfDate") != price_as_of
                       or _number(broker_nav.get("value"), positive=True) is None):
        limitations.append("The archived NAV lacks a valid observation on the portfolio price date.")
        broker_nav = None
    if broker_nav:
        nav_value = _money(_number(broker_nav.get("value"), positive=True))
        nav_date = broker_nav.get("asOfDate")
        if nav_value is not None:
            spot_value = nav_value
            price_as_of = str(nav_date) if nav_date else price_as_of
            spot_source = str(broker_nav.get("source") or "broker NAV snapshot")
    if isinstance(fund, Mapping) and "publicTicker" in fund:
        public_ticker = fund.get("publicTicker") if isinstance(fund.get("publicTicker"), str) else None
    if classification == "private_security" or (classification == "fund" and public_ticker == ticker and ticker[:1].isdigit()):
        public_ticker = None

    technical_symbol = public_ticker or ticker
    technicals = calculate_technicals(
        technical_symbol, prices_cache, ohlc_cache,
        as_of=price_as_of or as_of,
    )
    official = _official_facts(company)
    financial = _financial_screen(financial_row, financial_artifact)

    estimates = normalize_analyst_estimates(
        {"status": "not_requested", "asOf": as_of}, fetched_at=generated_at,
    )
    if classification == "operating_company":
        if allow_network:
            try:
                raw_estimates = analyst_fetcher(ticker, generated_at)
            except Exception as exc:  # caller-supplied/network fetchers fail closed
                raw_estimates = {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        else:
            raw_estimates = {
                "status": "network_disabled",
                "asOf": as_of,
                "error": "Network access disabled; no analyst target packet was requested.",
            }
        estimates = normalize_analyst_estimates(raw_estimates, fetched_at=generated_at)

    if classification == "fund" and broker_nav and spot_value is not None:
        method_kind = "NAV-only"
        method_reason = "Uses the verified same-day broker NAV; no public ticker proxy is substituted."
    elif classification == "fund" and public_ticker is None:
        method_kind = "unsupported"
        method_reason = "Fund identity needs a verified public ticker or a NAV observed on the portfolio price date."
    elif classification == "fund":
        method_kind = "technical-only"
        method_reason = "ETF/fund exposure uses market-price technical context, not company fair value."
    elif classification in {"private_security", "special_situation"}:
        method_kind = "unsupported"
        method_reason = "Security identity or structure is unsuitable for a public-company target-price screen."
    elif estimates["usableForScenarios"]:
        method_kind = "analyst-consensus"
        method_reason = "Yahoo low/median/high analyst targets pass the coverage and ordering checks."
    else:
        method_kind = "technical-only"
        method_reason = "No complete, ordered Yahoo target packet with at least three analysts is available."

    if method_kind == "analyst-consensus":
        quality = _quality_for_analyst(int(estimates["coverage"]), financial)
        scenarios = _analyst_scenarios(estimates, financial, spot_value)
        zones = _analyst_zones(estimates, quality, technicals, spot_value)
        gate = "REVIEW_ONLY"
    else:
        quality = _fallback_quality(method_kind, technicals)
        scenarios = []
        zones = _empty_zones()
        gate = "BLOCK" if method_kind == "unsupported" else "WATCH"
        limitations.append("No Bear/Base/Bull valuation targets or valuation-derived zones are published for this method.")

    if technicals["atr14"] is None:
        limitations.append("ATR14 is unavailable because the local OHLC cache lacks at least 15 valid bars; no close-only proxy is used.")
    if technicals["range52Week"]["status"] == "partial_history":
        limitations.append("The 52-week range uses all available trailing history but the cache does not span the full window.")
    if not official["available"] and classification == "operating_company":
        limitations.append("No issuer-reported deep-dive snapshot is linked for this security.")
    if classification == "operating_company" and not estimates["usableForScenarios"]:
        limitations.extend(estimates["limitations"])
    if method_kind == "NAV-only":
        limitations.append("NAV values the plan vehicle for the portfolio snapshot; it is not a fundamental fair-value estimate.")
    if classification == "private_security":
        limitations.append("The broker symbol may collide with an unrelated public security; publicTicker remains null and Yahoo is not queried.")

    shares = _number(row.get("shares"), positive=True)
    position_value = _number(row.get("value"))
    weight = _number(row.get("portfolioWeightPct"))
    return {
        "ticker": ticker,
        "publicTicker": public_ticker,
        "name": str(row.get("name") or ticker),
        "assetClass": row.get("assetClass"),
        "classification": classification,
        "position": {
            "shares": round(shares, 6) if shares is not None else None,
            "marketValue": _money(position_value),
            "portfolioWeightPct": _percent(weight),
            "source": row.get("_holdingSource") or "dashboard",
        },
        "method": {
            "kind": method_kind,
            "label": {
                "analyst-consensus": "Yahoo analyst consensus target screen",
                "technical-only": "Technical context only",
                "NAV-only": "Broker NAV only",
                "unsupported": "Unsupported valuation method",
            }[method_kind],
            "reason": method_reason,
            "horizon": "12-18 months",
            "screenGrade": True,
            "researchOnly": True,
            "draft": True,
            "fundamentalFairValue": False,
        },
        "spot": {
            "value": spot_value,
            "currency": str((broker_nav or {}).get("currency") or "USD"),
            "asOf": price_as_of,
            "source": spot_source,
        },
        "technicals": technicals,
        "officialFacts": official,
        "financialScreen": financial,
        "analystEstimates": estimates,
        "dataQuality": quality,
        "scenarios": scenarios,
        "zones": zones,
        "gate": gate,
        "limitations": list(dict.fromkeys(limitations)),
    }


def build_artifact(
    dashboard: Mapping[str, Any],
    *,
    financial_status: Mapping[str, Any] | None = None,
    prices_cache: Mapping[str, Any] | None = None,
    ohlc_cache: Mapping[str, Any] | None = None,
    company_deep_dives: Mapping[str, Any] | None = None,
    fund_research: Mapping[str, Any] | None = None,
    as_of: str | None = None,
    generated_at: str | None = None,
    allow_network: bool = False,
    analyst_fetcher: AnalystFetcher = fetch_yahoo_analyst_targets,
) -> dict[str, Any]:
    financial_status = financial_status or {}
    prices_cache = prices_cache or {}
    ohlc_cache = ohlc_cache or {}
    company_deep_dives = company_deep_dives or {}
    fund_research = fund_research or {}
    as_of = as_of or dt.date.today().isoformat()
    generated_at = generated_at or _now_utc()
    _date(as_of, "asOf")
    _utc_timestamp(generated_at, "generatedAt")

    rows, holding_snapshot = held_security_rows(dashboard, financial_status, prices_cache)
    snapshot_date = holding_snapshot.get("priceAsOf")
    if snapshot_date is not None and _date(str(snapshot_date), "priceAsOf") > _date(as_of, "asOf"):
        raise ValueError("asOf must not precede the holding snapshot priceAsOf")
    financial_map, _ = _financial_maps(financial_status)
    funds = _fund_map(fund_research)
    companies = _deep_dive_map(company_deep_dives)
    securities = [
        build_security_valuation(
            row,
            as_of=as_of,
            generated_at=generated_at,
            prices_cache=prices_cache,
            ohlc_cache=ohlc_cache,
            financial_row=financial_map.get(str(row.get("sym"))),
            financial_artifact=financial_status,
            company=companies.get(str(row.get("sym") or "").upper()),
            fund=funds.get(str(row.get("sym"))),
            allow_network=allow_network,
            analyst_fetcher=analyst_fetcher,
        )
        for row in rows
    ]
    method_counts = {kind: 0 for kind in ("analyst-consensus", "technical-only", "NAV-only", "unsupported")}
    for security in securities:
        method_counts[security["method"]["kind"]] += 1
    operating_count = sum(row["classification"] == "operating_company" for row in securities)
    analyst_count = method_counts["analyst-consensus"]
    price_as_of = holding_snapshot.get("priceAsOf")
    artifact = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": generated_at,
        "asOf": as_of,
        "priceAsOf": price_as_of,
        "horizon": "12-18 months",
        "researchOnly": True,
        "decisionGrade": False,
        "status": "draft_screen_grade",
        "holdingSnapshot": holding_snapshot,
        "methodology": {
            "analystThreshold": "At least 3 analysts plus finite, ordered Yahoo current/low/median/high values.",
            "scenarioAnchors": {"bear": "Yahoo low", "base": "Yahoo median", "bull": "Yahoo high"},
            "buyZone": "[min(Yahoo low, Base less quality margin), Base less quality margin]",
            "buyMarginOfSafetyPct": {"high": 15, "medium": 20, "low": 25},
            "qualityBands": {
                "high": "coverage >=10, subject to financial data-confidence cap",
                "medium": "coverage 5-9, subject to financial data-confidence cap",
                "low": "coverage 3-4 or low/missing financial data confidence",
            },
            "trimZone": "[Base, max(Base, Bull less 10%)]",
            "fundPolicy": "Funds use technical-only or verified broker NAV-only methods.",
            "fallbackPolicy": "No qualifying analyst packet means no valuation targets or valuation-derived zones.",
            "technicalPolicy": "EMA and range use prices_cache; ATR14 requires OHLC and is never replaced by a close-only proxy.",
            "fundamentalFairValue": False,
        },
        "coverage": {
            "heldNonOptionCount": len(rows),
            "includedCount": len(securities),
            "coveragePct": 100.0 if len(rows) == len(securities) else _percent(len(securities) / len(rows) * 100) if rows else 100.0,
            "missingTickers": sorted({str(row.get("sym")) for row in rows} - {row["ticker"] for row in securities}),
            "operatingCompanyCount": operating_count,
            "analystScenarioCount": analyst_count,
            "analystScenarioCoveragePct": _percent(analyst_count / operating_count * 100) if operating_count else None,
            "methodCounts": method_counts,
        },
        "securities": securities,
        "limitations": [
            "Draft screen-grade research only; not an investment recommendation or decision-grade valuation.",
            "Yahoo analyst targets are third-party estimates with undisclosed target vintages, not issuer guidance or internally modelled fair value.",
            "Official issuer-reported research, normalized fundamental screens, analyst estimates, and technical calculations are stored separately.",
            "Buy/trim zones are transparent mechanical calculations and require thesis, catalyst, liquidity, tax, and position-risk review before use.",
        ],
    }
    validate_artifact(artifact)
    return artifact


def validate_artifact(artifact: Mapping[str, Any]) -> None:
    if not _finite_tree(artifact):
        raise ValueError("artifact contains non-finite numbers")
    if artifact.get("schemaVersion") != SCHEMA_VERSION:
        raise ValueError(f"schemaVersion must be {SCHEMA_VERSION}")
    _utc_timestamp(artifact.get("generatedAt"), "generatedAt")
    _date(artifact.get("asOf"), "asOf")
    if artifact.get("priceAsOf") is not None:
        _date(artifact.get("priceAsOf"), "priceAsOf")
    if artifact.get("researchOnly") is not True or artifact.get("decisionGrade") is not False:
        raise ValueError("artifact must remain research-only and non-decision-grade")
    securities = artifact.get("securities")
    if not isinstance(securities, list):
        raise ValueError("securities must be a list")
    tickers = [row.get("ticker") for row in securities if isinstance(row, dict)]
    if len(tickers) != len(securities) or any(not ticker for ticker in tickers):
        raise ValueError("each security must have a ticker")
    if len(tickers) != len(set(tickers)):
        raise ValueError("security tickers must be unique")
    coverage = artifact.get("coverage")
    if not isinstance(coverage, dict) or coverage.get("heldNonOptionCount") != len(securities):
        raise ValueError("coverage must include every held non-option security")
    for row in securities:
        method = (row.get("method") or {}).get("kind")
        scenarios = row.get("scenarios")
        zones = row.get("zones") or {}
        estimates = row.get("analystEstimates") or {}
        range_52w = (row.get("technicals") or {}).get("range52Week") or {}
        low_52w, high_52w = range_52w.get("low"), range_52w.get("high")
        if low_52w is not None and high_52w is not None and low_52w > high_52w:
            raise ValueError(f"{row['ticker']} 52-week low exceeds high")
        spot_date = (row.get("spot") or {}).get("asOf")
        if spot_date is not None:
            _date(spot_date, f"{row['ticker']}.spot.asOf")
        technical_date = (row.get("technicals") or {}).get("asOf")
        if technical_date is not None:
            _date(technical_date, f"{row['ticker']}.technicals.asOf")
        estimate_date = estimates.get("asOf")
        if estimate_date is not None:
            _date(estimate_date, f"{row['ticker']}.analystEstimates.asOf")
        estimate_fetched = estimates.get("fetchedAt")
        if estimate_fetched is not None:
            _utc_timestamp(estimate_fetched, f"{row['ticker']}.analystEstimates.fetchedAt")
        target_values = [estimates.get(key) for key in ("low", "median", "high")]
        if any(value is not None for value in target_values):
            if any(value is None for value in target_values) or not target_values[0] <= target_values[1] <= target_values[2]:
                raise ValueError(f"{row['ticker']} analyst target packet is partial or unordered")
        if method == "analyst-consensus":
            if estimates.get("coverage") is None or estimates["coverage"] < MIN_ANALYST_COVERAGE:
                raise ValueError(f"{row['ticker']} analyst method lacks minimum coverage")
            if [item.get("case") for item in scenarios] != list(SCENARIO_ORDER):
                raise ValueError(f"{row['ticker']} scenarios must be bear/base/bull")
            expected = [estimates.get("low"), estimates.get("median"), estimates.get("high")]
            actual = [item.get("value") for item in scenarios]
            if expected != actual:
                raise ValueError(f"{row['ticker']} scenarios are not direct provider anchors")
            if not expected[0] <= expected[1] <= expected[2]:
                raise ValueError(f"{row['ticker']} targets are not ordered")
            for zone_name in ("buy", "trim"):
                zone = zones.get(zone_name)
                if not isinstance(zone, dict) or zone.get("low") is None or zone.get("high") is None or zone["low"] > zone["high"]:
                    raise ValueError(f"{row['ticker']} {zone_name} zone is invalid")
        else:
            if scenarios:
                raise ValueError(f"{row['ticker']} fallback method must not invent scenarios")
            if zones.get("buy") is not None or zones.get("trim") is not None:
                raise ValueError(f"{row['ticker']} fallback method must not invent valuation zones")
        if method in {"technical-only", "NAV-only", "unsupported"} and (row.get("method") or {}).get("fundamentalFairValue") is not False:
            raise ValueError(f"{row['ticker']} fallback must not be called fundamental fair value")
        if method == "NAV-only":
            spot = row.get("spot") or {}
            if _number(spot.get("value"), positive=True) is None or not spot.get("asOf"):
                raise ValueError("NAV-only valuation requires a positive dated NAV")


def generate_from_files(
    *,
    dashboard_path: str | Path = DEFAULT_DASHBOARD,
    output_path: str | Path = DEFAULT_OUTPUT,
    as_of: str | None = None,
    allow_network: bool = False,
    generated_at: str | None = None,
    analyst_fetcher: AnalystFetcher = fetch_yahoo_analyst_targets,
    financial_status_path: str | Path = DEFAULT_FINANCIAL_STATUS,
    prices_path: str | Path = DEFAULT_PRICES,
    ohlc_path: str | Path = DEFAULT_OHLC,
    deep_dives_path: str | Path = DEFAULT_DEEP_DIVES,
    fund_research_path: str | Path = DEFAULT_FUND_RESEARCH,
) -> dict[str, Any]:
    dashboard = read_dashboard_payload(dashboard_path)
    artifact = build_artifact(
        dashboard,
        financial_status=_load_json(financial_status_path),
        prices_cache=_load_json(prices_path),
        ohlc_cache=_load_json(ohlc_path),
        company_deep_dives=_load_json(deep_dives_path),
        fund_research=_load_json(fund_research_path),
        as_of=as_of,
        generated_at=generated_at,
        allow_network=allow_network,
        analyst_fetcher=analyst_fetcher,
    )
    atomic_write_json(output_path, artifact, indent=2)
    return artifact


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard", type=Path, default=DEFAULT_DASHBOARD)
    parser.add_argument("--as-of", help="Research cutoff date (YYYY-MM-DD); defaults to today.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--allow-network", action="store_true",
        help="Allow Yahoo analyst target requests. Without this flag all companies fail closed to technical-only.",
    )
    return parser.parse_args(argv)


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv)
    artifact = generate_from_files(
        dashboard_path=args.dashboard,
        output_path=args.output,
        as_of=args.as_of,
        allow_network=args.allow_network,
    )
    counts = artifact["coverage"]["methodCounts"]
    print(
        f"Wrote {args.output}: {artifact['coverage']['includedCount']} held non-option securities; "
        f"analyst={counts['analyst-consensus']}, technical={counts['technical-only']}, "
        f"NAV={counts['NAV-only']}, unsupported={counts['unsupported']}; "
        f"price as of {artifact['priceAsOf']}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
