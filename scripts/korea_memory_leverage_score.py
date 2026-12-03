#!/usr/bin/env python3
"""Six-month leverage-pressure model for Korea and its memory leaders.

The score is a transparent monitoring heuristic, not a crash probability and
not a substitute for issue-level margin balances or ETF creation/redemption
data.  It combines four observable daily components:

* 40% market margin crowding (KOFIA balances and customer funds)
* 10% KOSPI deleveraging pressure (drawdown and realized volatility)
* 40% Samsung/SK hynix equity pressure (drawdown and volatility)
* 10% listed SK hynix 2x-product pain (available only since launch)

Each raw metric is converted to a point-in-time midrank percentile using only
the trailing 126 sessions.  Missing components are never filled with zero;
weights are renormalized and the score is blocked below 60% weight coverage.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

import pandas as pd

try:
    from scripts import memory_evidence
    from scripts.artifact_io import atomic_write_json, atomic_write_text
except ModuleNotFoundError:  # direct ``python scripts/korea_memory_leverage_score.py``
    import memory_evidence
    from artifact_io import atomic_write_json, atomic_write_text


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CACHE = ROOT / "output" / "memory_flow_cache.json"
DEFAULT_OUT = ROOT / "output" / "korea_memory_leverage_score.json"
DEFAULT_CSV = ROOT / "output" / "korea_memory_leverage_daily.csv"
DEFAULT_PLOT = ROOT / "output" / "korea_memory_leverage_plot.svg"
DEFAULT_REPORT = ROOT / "output" / "korea_memory_leverage_report.md"

CORE_PRICE_SYMBOLS = ("^KS11", "005930.KS", "000660.KS")
LEVERAGED_ETF_SYMBOLS = ("0193T0.KS", "0195S0.KS", "0192L0.KS")
COMPONENT_WEIGHTS = {
    "marginCrowding": 0.40,
    "deleveraging": 0.10,
    "equityDrawdown": 0.40,
    "leveragedProductPain": 0.10,
}
SIX_MONTH_CALENDAR_DAYS = 183
ROLLING_SESSIONS = 126
MIN_RANK_OBSERVATIONS = 20
MIN_SCORE_WEIGHT = 0.60
KST = ZoneInfo("Asia/Seoul")


def finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def rounded(value: Any, digits: int = 2) -> float | None:
    number = finite(value)
    return round(number, digits) if number is not None else None


def clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def midrank_percentile(value: Any, values: Iterable[Any]) -> float | None:
    """Return a 0-100 empirical CDF percentile with average rank for ties."""
    needle = finite(value)
    clean = sorted(number for item in values if (number := finite(item)) is not None)
    if needle is None or not clean:
        return None
    below = sum(item < needle for item in clean)
    equal = sum(item == needle for item in clean)
    # Percent-rank convention: endpoints are 0/100 and ties receive midrank.
    if len(clean) == 1:
        return 50.0
    rank_zero_based = below + (equal - 1) / 2.0
    return round(100.0 * rank_zero_based / (len(clean) - 1), 4)


def rolling_midrank(
    series: pd.Series, *, window: int = ROLLING_SESSIONS,
    min_periods: int = MIN_RANK_OBSERVATIONS,
) -> pd.Series:
    """Point-in-time percentile; the observation never sees future values."""
    numeric = pd.to_numeric(series, errors="coerce")

    def rank_last(values: pd.Series) -> float:
        ranked = midrank_percentile(values.iloc[-1], values.tolist())
        return float("nan") if ranked is None else ranked

    return numeric.rolling(window=window, min_periods=min_periods).apply(rank_last, raw=False)


def _rows_frame(rows: Iterable[Mapping[str, Any]], columns: Iterable[str]) -> pd.DataFrame:
    wanted = list(columns)
    parsed: list[dict[str, Any]] = []
    for row in rows or []:
        try:
            date = pd.Timestamp(str(row.get("date"))).normalize()
        except (TypeError, ValueError):
            continue
        item: dict[str, Any] = {"date": date}
        for column in wanted:
            item[column] = finite(row.get(column))
        parsed.append(item)
    if not parsed:
        return pd.DataFrame(columns=wanted, index=pd.DatetimeIndex([], name="date"))
    frame = pd.DataFrame(parsed).drop_duplicates("date", keep="last").set_index("date").sort_index()
    return frame


def _price_frame(rows: Iterable[Mapping[str, Any]], as_of: dt.date) -> pd.DataFrame:
    frame = _rows_frame(rows, ("open", "high", "low", "close", "volume"))
    if frame.empty:
        return frame
    return frame.loc[frame.index.date <= as_of].copy()


def _pressure_frame(rows: Iterable[Mapping[str, Any]], as_of: dt.date) -> pd.DataFrame:
    frame = _price_frame(rows, as_of)
    if frame.empty or frame["close"].notna().sum() < MIN_RANK_OBSERVATIONS:
        return pd.DataFrame(index=frame.index)
    returns = frame["close"].pct_change()
    rolling_high = frame["close"].rolling(60, min_periods=10).max()
    drawdown = (1.0 - frame["close"] / rolling_high) * 100.0
    realized_vol = returns.rolling(20, min_periods=10).std(ddof=0) * math.sqrt(252.0) * 100.0
    downside = returns.clip(upper=0).abs().rolling(20, min_periods=10).mean() * 100.0
    drawdown_rank = rolling_midrank(drawdown)
    volatility_rank = rolling_midrank(realized_vol)
    downside_rank = rolling_midrank(downside)
    score = pd.concat((drawdown_rank, volatility_rank, downside_rank), axis=1).mean(axis=1, skipna=True)
    score[pd.concat((drawdown_rank, volatility_rank, downside_rank), axis=1).notna().sum(axis=1) < 2] = float("nan")
    return pd.DataFrame({
        "drawdown60Pct": drawdown,
        "realizedVol20Pct": realized_vol,
        "downsideMove20Pct": downside,
        "pressureScore": score.clip(0, 100),
    }, index=frame.index)


def _margin_frame(cache: Mapping[str, Any], as_of: dt.date) -> pd.DataFrame:
    kofia = cache.get("kofiaLeverage") or {}
    credit = _rows_frame(kofia.get("credit") or [], (
        "marginCreditTotalMillionKrw",
        "marginCreditKospiMillionKrw",
        "securitiesCollateralLoanMillionKrw",
    ))
    funds = _rows_frame(kofia.get("funds") or [], (
        "customerDepositMillionKrw", "forcedLiquidationMillionKrw",
        "forcedLiquidationRatioPct",
    ))
    if credit.empty or funds.empty:
        return pd.DataFrame()
    frame = credit.join(funds, how="outer").sort_index().ffill(limit=3)
    frame = frame.loc[frame.index.date <= as_of].copy()
    deposits = frame["customerDepositMillionKrw"].replace(0, float("nan"))
    frame["marginCreditToDepositsPct"] = frame["marginCreditTotalMillionKrw"] / deposits * 100.0
    frame["collateralLoanToDepositsPct"] = frame["securitiesCollateralLoanMillionKrw"] / deposits * 100.0
    frame["marginCredit20dChangePct"] = frame["marginCreditTotalMillionKrw"].pct_change(20) * 100.0
    frame["marginCreditDrawdown60Pct"] = (
        1.0 - frame["marginCreditTotalMillionKrw"]
        / frame["marginCreditTotalMillionKrw"].rolling(60, min_periods=10).max()
    ) * 100.0
    ranks = pd.concat({
        "ratio": rolling_midrank(frame["marginCreditToDepositsPct"]),
        "level": rolling_midrank(frame["marginCreditTotalMillionKrw"]),
        "collateral": rolling_midrank(frame["collateralLoanToDepositsPct"]),
        "momentum": rolling_midrank(frame["marginCredit20dChangePct"]),
        "unwind": rolling_midrank(frame["marginCreditDrawdown60Pct"]),
        "forced": rolling_midrank(frame["forcedLiquidationRatioPct"]),
    }, axis=1)
    # Level and ratio are the position-stock measures; acceleration, collateral
    # lending and forced liquidations are secondary confirmation.
    weights = pd.Series({
        "ratio": 0.25, "level": 0.20, "collateral": 0.10,
        "momentum": 0.10, "unwind": 0.25, "forced": 0.10,
    })
    numerator = ranks.mul(weights, axis=1).sum(axis=1, skipna=True)
    denominator = ranks.notna().mul(weights, axis=1).sum(axis=1)
    frame["marginCrowdingScore"] = (numerator / denominator.replace(0, float("nan"))).clip(0, 100)
    frame.loc[denominator < 0.60, "marginCrowdingScore"] = float("nan")
    return frame


def _leveraged_product_frame(cache: Mapping[str, Any], as_of: dt.date) -> pd.DataFrame:
    prices = cache.get("priceHistory") or {}
    parts: list[pd.DataFrame] = []
    for symbol in LEVERAGED_ETF_SYMBOLS:
        pressure = _pressure_frame(prices.get(symbol) or [], as_of)
        if not pressure.empty:
            parts.append(pressure[["drawdown60Pct", "pressureScore"]].rename(columns={
                "drawdown60Pct": f"{symbol}:drawdown",
                "pressureScore": f"{symbol}:score",
            }))
    if not parts:
        return pd.DataFrame()
    joined = pd.concat(parts, axis=1).sort_index()
    score_columns = [column for column in joined if column.endswith(":score")]
    drawdown_columns = [column for column in joined if column.endswith(":drawdown")]
    joined["leveragedProductPainScore"] = joined[score_columns].mean(axis=1, skipna=True)
    joined["averageLeveragedProductDrawdownPct"] = joined[drawdown_columns].mean(axis=1, skipna=True)
    joined.loc[joined[score_columns].notna().sum(axis=1) == 0, "leveragedProductPainScore"] = float("nan")
    return joined


def _align_score(frame: pd.DataFrame, column: str, index: pd.DatetimeIndex, limit: int = 3) -> pd.Series:
    if frame.empty or column not in frame:
        return pd.Series(float("nan"), index=index, dtype=float)
    return frame[column].reindex(index).ffill(limit=limit)


def _weighted_score(values: Mapping[str, float | None], weights: Mapping[str, float]) -> tuple[float | None, float]:
    available = [(key, finite(values.get(key))) for key in weights]
    covered_weight = sum(weights[key] for key, value in available if value is not None)
    if covered_weight < MIN_SCORE_WEIGHT:
        return None, round(covered_weight, 4)
    score = sum(weights[key] * value for key, value in available if value is not None) / covered_weight
    return round(clamp(score), 2), round(covered_weight, 4)


def _entity_score(parts: Iterable[tuple[float | None, float]], minimum: float = 0.55) -> float | None:
    clean = [(value, weight) for raw, weight in parts if (value := finite(raw)) is not None]
    coverage = sum(weight for _, weight in clean)
    if coverage < minimum:
        return None
    return round(clamp(sum(value * weight for value, weight in clean) / coverage), 2)


def _level(score: float | None) -> str:
    if score is None:
        return "BLOCK_DATA"
    if score < 25:
        return "LOW"
    if score < 45:
        return "WATCH"
    if score < 65:
        return "ELEVATED"
    if score < 80:
        return "HIGH"
    return "CRITICAL"


def _component(score: Any, raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {
        "score": rounded(score),
        "level": _level(finite(score)),
        "raw": {key: rounded(value, 4) for key, value in (raw or {}).items()},
    }


def _change(current: Any, previous: Any) -> float | None:
    current_number, previous_number = finite(current), finite(previous)
    if current_number is None or previous_number is None:
        return None
    return round(current_number - previous_number, 2)


def _coverage(
    rows: Iterable[Mapping[str, Any]], as_of: dt.date,
    start_date: dt.date | None = None,
) -> dict[str, Any]:
    dates: list[dt.date] = []
    for row in rows or []:
        try:
            date = dt.date.fromisoformat(str(row.get("date")))
        except (TypeError, ValueError):
            continue
        if date <= as_of and (start_date is None or date >= start_date):
            dates.append(date)
    ordered = sorted(set(dates))
    return {
        "observations": len(ordered),
        "first": ordered[0].isoformat() if ordered else None,
        "last": ordered[-1].isoformat() if ordered else None,
    }


def _default_as_of(cache: Mapping[str, Any], now: dt.datetime | None = None) -> dt.date:
    current = now or dt.datetime.now().astimezone()
    korea = current.astimezone(KST)
    latest_closed = korea.date() if korea.time() >= dt.time(15, 30) else korea.date() - dt.timedelta(days=1)
    candidates: list[dt.date] = []
    for rows in (
        ((cache.get("priceHistory") or {}).get("^KS11") or []),
        (((cache.get("kofiaLeverage") or {}).get("credit") or [])),
        (((cache.get("kofiaLeverage") or {}).get("funds") or [])),
    ):
        dates = []
        for row in rows:
            try:
                date = dt.date.fromisoformat(str(row.get("date")))
            except (TypeError, ValueError):
                continue
            if date <= latest_closed:
                dates.append(date)
        if dates:
            candidates.append(max(dates))
    if not candidates:
        raise ValueError("cache has no completed Korea/KOFIA dates")
    return min(candidates)


def build_score_document(
    cache: Mapping[str, Any], as_of: dt.date,
    *, generated_at: str | None = None,
) -> dict[str, Any]:
    prices = cache.get("priceHistory") or {}
    pressure = {symbol: _pressure_frame(prices.get(symbol) or [], as_of) for symbol in CORE_PRICE_SYMBOLS}
    margin = _margin_frame(cache, as_of)
    products = _leveraged_product_frame(cache, as_of)

    master = pressure["^KS11"].index if not pressure["^KS11"].empty else pd.DatetimeIndex([])
    if master.empty:
        all_dates = sorted({stamp for frame in pressure.values() for stamp in frame.index})
        master = pd.DatetimeIndex(all_dates)
    master = master[master.date <= as_of]
    if master.empty:
        raise ValueError("cache has no usable core price history at or before as-of")

    aligned_margin = _align_score(margin, "marginCrowdingScore", master)
    aligned_kospi = _align_score(pressure["^KS11"], "pressureScore", master)
    aligned_samsung = _align_score(pressure["005930.KS"], "pressureScore", master)
    aligned_hynix = _align_score(pressure["000660.KS"], "pressureScore", master)
    aligned_product = _align_score(products, "leveragedProductPainScore", master)

    rows: list[dict[str, Any]] = []
    for stamp in master:
        equity_values = [finite(aligned_samsung.loc[stamp]), finite(aligned_hynix.loc[stamp])]
        equity_clean = [value for value in equity_values if value is not None]
        equity_score = sum(equity_clean) / len(equity_clean) if equity_clean else None
        components = {
            "marginCrowding": finite(aligned_margin.loc[stamp]),
            "deleveraging": finite(aligned_kospi.loc[stamp]),
            "equityDrawdown": equity_score,
            "leveragedProductPain": finite(aligned_product.loc[stamp]),
        }
        score, weight_coverage = _weighted_score(components, COMPONENT_WEIGHTS)
        entities = {
            "kospi": _entity_score(((components["marginCrowding"], 0.70), (components["deleveraging"], 0.30))),
            "samsung": _entity_score((
                (components["marginCrowding"], 0.40), (components["deleveraging"], 0.20),
                (finite(aligned_samsung.loc[stamp]), 0.40),
            )),
            "skHynix": _entity_score((
                (components["marginCrowding"], 0.35), (components["deleveraging"], 0.15),
                (finite(aligned_hynix.loc[stamp]), 0.35), (components["leveragedProductPain"], 0.15),
            )),
        }
        rows.append({
            "date": stamp.date().isoformat(),
            "score": score,
            "level": _level(score),
            "weightCoverage": weight_coverage,
            "components": {key: rounded(value) for key, value in components.items()},
            "entities": entities,
        })

    cutoff = (pd.Timestamp(as_of) - pd.DateOffset(months=6)).date()
    rows = [row for row in rows if dt.date.fromisoformat(row["date"]) >= cutoff]
    if not rows:
        raise ValueError("no observations remain inside six-month window")
    latest_row = rows[-1]
    scores = [row["score"] for row in rows[-ROLLING_SESSIONS:] if row["score"] is not None]
    current_percentile = midrank_percentile(latest_row["score"], scores)
    valid_rows = [row for row in rows if row.get("score") is not None]
    prior_row = valid_rows[-2] if len(valid_rows) >= 2 else None
    prior_five_row = valid_rows[-6] if len(valid_rows) >= 6 else None
    peak_row = max(valid_rows, key=lambda row: row["score"]) if valid_rows else None

    missing_core = [symbol for symbol in CORE_PRICE_SYMBOLS if pressure[symbol].empty]
    reasons: list[str] = []
    status = "PASS"
    if latest_row["weightCoverage"] < MIN_SCORE_WEIGHT:
        status = "BLOCK"
        reasons.append("insufficient available component weight")
    if missing_core:
        status = "BLOCK" if status == "BLOCK" else "WARN"
        reasons.extend(f"missing core price series: {symbol}" for symbol in missing_core)
    if products.empty:
        status = "BLOCK" if status == "BLOCK" else "WARN"
        reasons.append("leveraged-product history unavailable")
    fetch_errors = cache.get("fetchErrors") or {}
    if fetch_errors:
        status = "BLOCK" if status == "BLOCK" else "WARN"
        reasons.append("one or more source refreshes reported errors")
    if not reasons:
        reasons.append("required score components are current and sufficiently covered")

    latest_components: dict[str, dict[str, Any]] = {}
    latest_stamp = pd.Timestamp(latest_row["date"])
    current_margin = margin.reindex(master).ffill(limit=3).loc[latest_stamp] if not margin.empty else {}
    latest_components["marginCrowding"] = _component(latest_row["components"]["marginCrowding"], {
        "marginCreditToDepositsPct": finite(current_margin.get("marginCreditToDepositsPct")),
        "marginCreditTotalTrillionKrw": rounded(current_margin.get("marginCreditTotalMillionKrw") / 1_000_000, 3) if finite(current_margin.get("marginCreditTotalMillionKrw")) is not None else None,
        "marginCredit20dChangePct": finite(current_margin.get("marginCredit20dChangePct")),
        "marginCreditDrawdown60Pct": finite(current_margin.get("marginCreditDrawdown60Pct")),
        "forcedLiquidationRatioPct": finite(current_margin.get("forcedLiquidationRatioPct")),
    })
    latest_components["deleveraging"] = _component(latest_row["components"]["deleveraging"], {
        "kospiDrawdown60Pct": pressure["^KS11"]["drawdown60Pct"].asof(latest_stamp) if not pressure["^KS11"].empty else None,
        "kospiRealizedVol20Pct": pressure["^KS11"]["realizedVol20Pct"].asof(latest_stamp) if not pressure["^KS11"].empty else None,
    })
    latest_components["equityDrawdown"] = _component(latest_row["components"]["equityDrawdown"], {
        "samsungDrawdown60Pct": pressure["005930.KS"]["drawdown60Pct"].asof(latest_stamp) if not pressure["005930.KS"].empty else None,
        "skHynixDrawdown60Pct": pressure["000660.KS"]["drawdown60Pct"].asof(latest_stamp) if not pressure["000660.KS"].empty else None,
        "samsungRealizedVol20Pct": pressure["005930.KS"]["realizedVol20Pct"].asof(latest_stamp) if not pressure["005930.KS"].empty else None,
        "skHynixRealizedVol20Pct": pressure["000660.KS"]["realizedVol20Pct"].asof(latest_stamp) if not pressure["000660.KS"].empty else None,
    })
    latest_components["leveragedProductPain"] = _component(latest_row["components"]["leveragedProductPain"], {
        "averageLeveragedProductDrawdownPct": products["averageLeveragedProductDrawdownPct"].asof(latest_stamp) if not products.empty else None,
    })

    latest = {
        "date": latest_row["date"],
        "score": latest_row["score"],
        "level": latest_row["level"],
        "change1d": _change(latest_row["score"], (prior_row or {}).get("score")),
        "change5d": _change(latest_row["score"], (prior_five_row or {}).get("score")),
        "percentile126d": rounded(current_percentile, 1),
        "entities": {
            key: {
                "score": value,
                "level": _level(value),
                "change1d": _change(value, ((prior_row or {}).get("entities") or {}).get(key)),
                "change5d": _change(value, ((prior_five_row or {}).get("entities") or {}).get(key)),
            }
            for key, value in latest_row["entities"].items()
        },
        "sixMonthPeak": {
            "date": peak_row.get("date") if peak_row else None,
            "score": peak_row.get("score") if peak_row else None,
            "distancePoints": _change(latest_row["score"], peak_row.get("score") if peak_row else None),
        },
        "components": latest_components,
        "dataQuality": {
            "status": status,
            "weightCoverage": latest_row["weightCoverage"],
            "reasons": reasons,
        },
    }
    generated = generated_at or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    source_coverage = {
        "priceHistory": {
            symbol: _coverage((cache.get("priceHistory") or {}).get(symbol) or [], as_of, cutoff)
            for symbol in (*CORE_PRICE_SYMBOLS, *LEVERAGED_ETF_SYMBOLS)
        },
        "kofiaLeverage": {
            key: _coverage(((cache.get("kofiaLeverage") or {}).get(key) or []), as_of, cutoff)
            for key in ("credit", "funds")
        },
        "investorFlow": {
            symbol: _coverage(rows, as_of, cutoff)
            for symbol, rows in sorted((cache.get("investorFlow") or {}).items())
            if symbol in (*CORE_PRICE_SYMBOLS, *LEVERAGED_ETF_SYMBOLS)
        },
        "krxShort": {
            symbol: _coverage(rows, as_of, cutoff)
            for symbol, rows in sorted((cache.get("krxShort") or {}).items())
            if symbol in CORE_PRICE_SYMBOLS
        },
        "securitiesLending": {
            symbol: _coverage(rows, as_of, cutoff)
            for symbol, rows in sorted((cache.get("securitiesLending") or {}).items())
            if symbol in CORE_PRICE_SYMBOLS
        },
        "fetchErrors": cache.get("fetchErrors") or {},
        "note": "flow, KRX short-sale and lending histories are retained as diagnostics; they are not treated as directional leverage without issue-level financing or signed-position data",
    }
    return {
        "schemaVersion": 1,
        "title": "Korea Memory Leverage Pressure",
        "generatedAt": generated,
        "asOf": as_of.isoformat(),
        "window": {
            "calendarDays": SIX_MONTH_CALENDAR_DAYS,
            "rollingSessions": ROLLING_SESSIONS,
            "firstObservation": rows[0]["date"],
            "lastObservation": rows[-1]["date"],
            "observations": len(rows),
            "validScoreObservations": len(valid_rows),
        },
        "definition": "0-100 percentile score of observable leverage crowding and deleveraging pressure; higher means more crowded/stressed, not a forecast probability.",
        "researchOnly": True,
        "bands": [
            {"min": 0, "max": 24.99, "id": "LOW", "label": "低"},
            {"min": 25, "max": 44.99, "id": "WATCH", "label": "关注"},
            {"min": 45, "max": 64.99, "id": "ELEVATED", "label": "升高"},
            {"min": 65, "max": 79.99, "id": "HIGH", "label": "高"},
            {"min": 80, "max": 100, "id": "CRITICAL", "label": "临界"},
        ],
        "model": {
            "componentWeights": COMPONENT_WEIGHTS,
            "normalization": "point-in-time trailing-126-session midrank percentile",
            "missingData": "no zero imputation; renormalize available weights; block below 60% coverage",
            "dailyChangeConvention": "1d and 5d changes compare the prior one and five valid score sessions",
            "entityScores": {
                "kospi": "70% margin crowding + 30% KOSPI pressure",
                "samsung": "40% margin crowding + 20% KOSPI pressure + 40% Samsung pressure",
                "skHynix": "35% margin crowding + 15% KOSPI pressure + 35% SK hynix pressure + 15% 2x-product pain",
            },
        },
        "structuralLeverage": {
            "asOf": "2026-03-31",
            "samsung": {"debtToEquityPct": 4.76, "netDebtToEquityPct": -25.52, "operatingLeverageQoq": 2.65},
            "skHynix": {"debtToEquityPct": 11.75, "netDebtToEquityPct": -21.30, "operatingLeverageQoq": 1.60},
            "caveat": "quarterly balance-sheet and one-quarter operating-leverage observations are reported separately, not interpolated into daily scores",
        },
        "latest": latest,
        "sourceCoverage": source_coverage,
        "evidenceCoverage": memory_evidence.evidence_coverage(cache, as_of.isoformat()),
        "timeSeries": rows,
        "decisionGrade": False,
        "dataGaps": [
            "The daily share-balance series and the sparse reported KRW balances are shown separately. Daily issue-level loan principal and forced sales remain incomplete.",
            "Historical ETF listed units and total assets, gross creation/redemption legs, swap exposure and signed dealer positions remain incomplete.",
            "Daily index concentration and memory ASP data are not available in the connected official series.",
        ],
        "disclaimer": "Research monitoring only; not investment advice or a crash-probability model.",
    }


def _fmt_score(value: Any) -> str:
    number = finite(value)
    return "" if number is None else f"{number:.2f}"


def render_svg(document: Mapping[str, Any]) -> str:
    rows = document.get("timeSeries") or []
    width, height = 1200, 650
    left, right, top, bottom = 78, 155, 48, 62
    plot_w, plot_h = width - left - right, height - top - bottom
    if not rows:
        raise ValueError("cannot render empty time series")

    def x_at(index: int) -> float:
        return left + (plot_w * index / max(1, len(rows) - 1))

    def y_at(value: float) -> float:
        return top + plot_h * (1.0 - clamp(value) / 100.0)

    series = (
        ("score", "综合", "#7c3aed"),
        ("kospi", "KOSPI", "#2563eb"),
        ("samsung", "三星", "#0891b2"),
        ("skHynix", "SK海力士", "#dc2626"),
    )
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc">',
        '<title id="title">Korea Memory Leverage Pressure</title>',
        '<desc id="desc">Six-month leverage pressure scores from zero to one hundred for the composite, KOSPI, Samsung Electronics, and SK hynix.</desc>',
        '<rect width="1200" height="650" fill="#ffffff"/>',
    ]
    bands = ((80, 100, "#fee2e2"), (65, 80, "#ffedd5"), (45, 65, "#fef9c3"), (25, 45, "#e0f2fe"), (0, 25, "#dcfce7"))
    for low, high, color in bands:
        parts.append(f'<rect x="{left}" y="{y_at(high):.2f}" width="{plot_w}" height="{y_at(low)-y_at(high):.2f}" fill="{color}"/>')
    for tick in range(0, 101, 20):
        y = y_at(tick)
        parts.append(f'<line x1="{left}" y1="{y:.2f}" x2="{left+plot_w}" y2="{y:.2f}" stroke="#cbd5e1" stroke-width="1"/>')
        parts.append(f'<text x="{left-12}" y="{y+4:.2f}" text-anchor="end" font-family="system-ui,sans-serif" font-size="12" fill="#475569">{tick}</text>')
    date_ticks = sorted(set((0, len(rows) // 4, len(rows) // 2, 3 * len(rows) // 4, len(rows) - 1)))
    for index in date_ticks:
        x = x_at(index)
        label = html.escape(str(rows[index].get("date") or ""))
        parts.append(f'<line x1="{x:.2f}" y1="{top+plot_h}" x2="{x:.2f}" y2="{top+plot_h+5}" stroke="#64748b"/>')
        parts.append(f'<text x="{x:.2f}" y="{top+plot_h+24}" text-anchor="middle" font-family="system-ui,sans-serif" font-size="12" fill="#475569">{label}</text>')
    parts.append(f'<text x="{left}" y="27" font-family="system-ui,sans-serif" font-size="18" font-weight="600" fill="#0f172a">Korea Memory Leverage Pressure · 6M</text>')
    last_labels: list[tuple[str, str, float, float, float]] = []
    for key, label, color in series:
        points: list[str] = []
        last: tuple[float, float, float] | None = None
        for index, row in enumerate(rows):
            raw = row.get("score") if key == "score" else (row.get("entities") or {}).get(key)
            value = finite(raw)
            if value is None:
                continue
            x, y = x_at(index), y_at(value)
            points.append(f"{x:.2f},{y:.2f}")
            last = (x, y, value)
        if len(points) >= 2:
            parts.append(f'<polyline points="{" ".join(points)}" fill="none" stroke="{color}" stroke-width="{3 if key == "score" else 2}" stroke-linejoin="round" stroke-linecap="round"/>')
        if last:
            x, y, value = last
            parts.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{4 if key == "score" else 3}" fill="{color}"/>')
            last_labels.append((label, color, x, y, value))
    # Direct labels use leader lines and collision-free vertical placement.
    ordered_labels = sorted(last_labels, key=lambda item: item[3])
    placed: list[list[Any]] = []
    for item in ordered_labels:
        target_y = max(item[3], (placed[-1][5] + 18.0) if placed else top + 8.0)
        placed.append([*item, target_y])
    if placed and placed[-1][5] > top + plot_h - 8:
        shift = placed[-1][5] - (top + plot_h - 8)
        for item in placed:
            item[5] -= shift
    for label, color, x, original_y, value, label_y in placed:
        parts.append(f'<line x1="{x+4:.2f}" y1="{original_y:.2f}" x2="{left+plot_w+7:.2f}" y2="{label_y-4:.2f}" stroke="{color}" stroke-width="1"/>')
        parts.append(f'<text x="{left+plot_w+10}" y="{label_y:.2f}" font-family="system-ui,sans-serif" font-size="12" fill="{color}">{html.escape(label)} {value:.1f}</text>')
    parts.append(f'<text x="18" y="{top+plot_h/2:.2f}" transform="rotate(-90 18 {top+plot_h/2:.2f})" text-anchor="middle" font-family="system-ui,sans-serif" font-size="12" fill="#475569">压力分数（0–100）</text>')
    parts.append('</svg>')
    return "".join(parts)


def _report_number(value: Any, digits: int = 1, suffix: str = "") -> str:
    number = finite(value)
    return "—" if number is None else f"{number:,.{digits}f}{suffix}"


def _report_change(value: Any) -> str:
    number = finite(value)
    return "—" if number is None else f"{number:+.2f} pts"


def render_report(document: Mapping[str, Any]) -> str:
    latest = document.get("latest") or {}
    entities = latest.get("entities") or {}
    components = latest.get("components") or {}
    quality = latest.get("dataQuality") or {}
    window = document.get("window") or {}
    peak = latest.get("sixMonthPeak") or {}
    labels = {
        "kospi": "KOSPI",
        "samsung": "Samsung Electronics",
        "skHynix": "SK hynix",
    }
    lines = [
        "# Korea Memory Leverage Pressure — Daily Report",
        "",
        f"- As of: {document.get('asOf') or '—'}",
        f"- Generated: {document.get('generatedAt') or '—'}",
        f"- Data quality: **{quality.get('status') or '—'}** · score-weight coverage {_report_number((finite(quality.get('weightCoverage')) or 0) * 100, 0, '%')}",
        "",
        "## Current Score",
        "",
        "| Scope | Score | Level | 1-session | 5-session |",
        "| --- | ---: | --- | ---: | ---: |",
        f"| Composite | {_report_number(latest.get('score'))} | {latest.get('level') or '—'} | {_report_change(latest.get('change1d'))} | {_report_change(latest.get('change5d'))} |",
    ]
    for key in ("kospi", "samsung", "skHynix"):
        item = entities.get(key) or {}
        lines.append(
            f"| {labels[key]} | {_report_number(item.get('score'))} | {item.get('level') or '—'} | "
            f"{_report_change(item.get('change1d'))} | {_report_change(item.get('change5d'))} |"
        )
    lines.extend([
        "",
        f"Current composite percentile: **P{_report_number(latest.get('percentile126d'), 1)}** across {window.get('validScoreObservations') or 0} valid sessions.",
        f"Six-month peak: **{_report_number(peak.get('score'))}** on {peak.get('date') or '—'}; current is {_report_change(peak.get('distancePoints'))} from that peak.",
        "",
        "## Components",
        "",
        "| Component | Weight | Score | Level | Key raw observation |",
        "| --- | ---: | ---: | --- | --- |",
    ])
    component_rows = (
        ("marginCrowding", "Market margin crowding", "40%", "marginCreditToDepositsPct", "% credit/customer funds"),
        ("deleveraging", "KOSPI deleveraging", "10%", "kospiDrawdown60Pct", "% 60-session drawdown"),
        ("equityDrawdown", "Samsung/SK hynix pressure", "40%", "skHynixDrawdown60Pct", "% SK hynix drawdown"),
        ("leveragedProductPain", "SK hynix 2x-product pain", "10%", "averageLeveragedProductDrawdownPct", "% average product drawdown"),
    )
    for key, label, weight, raw_key, raw_label in component_rows:
        item = components.get(key) or {}
        raw = item.get("raw") or {}
        lines.append(
            f"| {label} | {weight} | {_report_number(item.get('score'))} | {item.get('level') or '—'} | "
            f"{_report_number(raw.get(raw_key), 2)}{raw_label} |"
        )
    lines.extend([
        "",
        "## Interpretation",
        "",
        "- Higher scores mean observable leverage is more crowded or under greater unwind pressure; they do not predict price direction.",
        "- Quarterly balance-sheet and operating leverage remain separate structural observations and are not interpolated into the daily series.",
        "- KRX short transactions, investor flows, and lending balances remain diagnostics because they do not reveal signed directional leverage on their own.",
        "",
        "## Data Gaps",
        "",
    ])
    lines.extend(f"- {gap}" for gap in document.get("dataGaps") or [])
    lines.extend(memory_evidence.report_lines(document.get("evidenceCoverage")))
    lines.extend(["", f"> {document.get('disclaimer') or 'Research monitoring only.'}", ""])
    return "\n".join(lines)


def write_outputs(
    document: Mapping[str, Any], json_path: Path, csv_path: Path, svg_path: Path,
    report_path: Path | None = None,
) -> None:
    atomic_write_json(json_path, document)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "date", "score", "level", "weightCoverage", "kospiScore", "samsungScore", "skHynixScore",
        "marginCrowding", "deleveraging", "equityDrawdown", "leveragedProductPain",
    ]
    rows = []
    for row in document.get("timeSeries") or []:
        components = row.get("components") or {}
        entities = row.get("entities") or {}
        rows.append({
            "date": row.get("date"), "score": _fmt_score(row.get("score")), "level": row.get("level"),
            "weightCoverage": row.get("weightCoverage"),
            "kospiScore": _fmt_score(entities.get("kospi")),
            "samsungScore": _fmt_score(entities.get("samsung")),
            "skHynixScore": _fmt_score(entities.get("skHynix")),
            "marginCrowding": _fmt_score(components.get("marginCrowding")),
            "deleveraging": _fmt_score(components.get("deleveraging")),
            "equityDrawdown": _fmt_score(components.get("equityDrawdown")),
            "leveragedProductPain": _fmt_score(components.get("leveragedProductPain")),
        })
    # csv is intentionally written without pandas so output is deterministic.
    temporary = csv_path.with_name(f".{csv_path.name}.tmp")
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(csv_path)
    atomic_write_text(svg_path, render_svg(document))
    if report_path is not None:
        atomic_write_text(report_path, render_report(document))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build the six-month Korea memory leverage-pressure score.")
    parser.add_argument("--cache", default=str(DEFAULT_CACHE))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--csv", default=str(DEFAULT_CSV))
    parser.add_argument("--plot", default=str(DEFAULT_PLOT))
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    parser.add_argument("--as-of", help="completed-session cutoff YYYY-MM-DD")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cache_path = Path(args.cache)
    if not cache_path.is_file():
        raise SystemExit(f"!! missing cache: {cache_path}")
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    try:
        as_of = dt.date.fromisoformat(args.as_of) if args.as_of else _default_as_of(cache)
    except ValueError as exc:
        raise SystemExit(f"!! invalid as-of/data: {exc}") from exc
    document = build_score_document(cache, as_of)
    write_outputs(
        document, Path(args.out), Path(args.csv), Path(args.plot), Path(args.report),
    )
    latest = document["latest"]
    print(f"Korea memory leverage: {latest['score']}/100 {latest['level']} as of {latest['date']}")
    print(f"Six-month percentile: P{latest['percentile126d']} · quality={latest['dataQuality']['status']}")
    print(f"JSON: {args.out}\nCSV: {args.csv}\nPlot: {args.plot}\nReport: {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
