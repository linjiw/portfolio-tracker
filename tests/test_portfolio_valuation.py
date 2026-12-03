import json
import math
from pathlib import Path

import pytest

from scripts import portfolio_valuation as valuation


AS_OF = "2026-08-14"
PRICE_AS_OF = "2026-08-13"
GENERATED_AT = "2026-08-14T12:00:00Z"


def price_series(start=70.0, count=400):
    first = valuation.dt.date(2025, 7, 10)
    return {
        (first + valuation.dt.timedelta(days=index)).isoformat(): round(start + index * 0.10, 2)
        for index in range(count)
    }


def ohlc_series(start=95.0, count=40):
    first = valuation.dt.date(2026, 7, 1)
    return {
        (first + valuation.dt.timedelta(days=index)).isoformat(): {
            "open": start + index,
            "high": start + index + 2,
            "low": start + index - 1,
            "close": start + index + 1,
        }
        for index in range(count)
    }


def fixtures():
    dashboard = {
        "summary": {"priceAsOf": PRICE_AS_OF},
        "stocks": [
            {
                "sym": "GOOD",
                "name": "GOOD OPERATING COMPANY",
                "assetClass": "个股",
                "held": True,
                "shares": 10,
                "curPrice": 100,
                "value": 1000,
            },
            {
                "sym": "NOCOV",
                "name": "NO COVERAGE INC",
                "assetClass": "个股",
                "held": True,
                "shares": 5,
                "curPrice": 50,
                "value": 250,
            },
            {
                "sym": "QQQ",
                "name": "INVESCO QQQ TR UNIT SER 1",
                "assetClass": "宽基指数ETF",
                "held": True,
                "shares": 2,
                "curPrice": 110,
                "value": 220,
            },
            {
                "sym": "PLAN2065",
                "name": "VANGUARD TARGET 2065",
                "assetClass": "目标日期基金",
                "held": True,
                "shares": 2.5,
                "curPrice": 20.00,
                "value": 50.00,
            },
            {
                "sym": "OLD",
                "name": "CLOSED POSITION",
                "assetClass": "个股",
                "held": False,
                "shares": 0,
                "curPrice": 10,
                "value": 0,
            },
        ],
        "options": [{"sym": "-GOOD261218C100", "qty": 1}],
    }
    financial_status = {
        "asOfDate": PRICE_AS_OF,
        "scores": [
            {
                "ticker": "GOOD",
                "financialStatusScore": 88,
                "finalScore": 80,
                "dataConfidenceScore": 85,
                "gate": "CLEAR",
                "components": {"valuation": 75, "growth": 90},
                "metrics": {
                    "priceToEarningsTTM": 24,
                    "freeCashFlowYieldTTM": 0.04,
                },
            },
            {
                "ticker": "NOCOV",
                "financialStatusScore": 60,
                "finalScore": 55,
                "dataConfidenceScore": 65,
                "gate": "EARNINGS_WATCH",
                "components": {"valuation": 45},
                "metrics": {"priceToEarningsTTM": 40},
            },
        ],
    }
    prices = {
        "GOOD": price_series(60),
        "NOCOV": price_series(30),
        "QQQ": price_series(80),
    }
    ohlc = {"GOOD": ohlc_series(), "QQQ": ohlc_series(105)}
    deep_dives = {
        "companies": [{
            "ticker": "GOOD",
            "aliases": [],
            "researchAsOf": "2026-08-13T22:00:00Z",
            "financialSnapshots": [{
                "kind": "reported",
                "period": "2026-Q2",
                "label": "Q2 reported",
                "metrics": [
                    {"id": "good_revenue", "label": "Revenue", "value": 1000, "unit": "USD million"},
                    {"id": "good_health_score", "label": "Health", "value": 88, "unit": "derived research score"},
                ],
            }],
        }],
    }
    fund_research = {
        "funds": [
            {"ticker": "QQQ", "publicTicker": "QQQ", "productType": "nasdaq_100_index_etf"},
            {
                "ticker": "PLAN2065",
                "publicTicker": None,
                "productType": "target_date_fund_plan_wrapper",
                "brokerNav": {
                    "value": 20.00,
                    "currency": "USD",
                    "asOfDate": PRICE_AS_OF,
                    "source": "broker_position_snapshot",
                },
            },
        ],
    }
    return dashboard, financial_status, prices, ohlc, deep_dives, fund_research


def build_sample():
    dashboard, financial, prices, ohlc, deep_dives, funds = fixtures()
    calls = []

    def fetcher(symbol, fetched_at):
        calls.append((symbol, fetched_at))
        if symbol == "GOOD":
            return {
                "source": "Yahoo Finance analyst_price_targets",
                "asOf": AS_OF,
                "current": 100,
                "low": 80,
                "median": 120,
                "high": 160,
                "coverage": 8,
            }
        return {"source": "Yahoo Finance analyst_price_targets", "asOf": AS_OF, "coverage": 0}

    artifact = valuation.build_artifact(
        dashboard,
        financial_status=financial,
        prices_cache=prices,
        ohlc_cache=ohlc,
        company_deep_dives=deep_dives,
        fund_research=funds,
        as_of=AS_OF,
        generated_at=GENERATED_AT,
        allow_network=True,
        analyst_fetcher=fetcher,
    )
    return artifact, calls


def by_ticker(artifact):
    return {row["ticker"]: row for row in artifact["securities"]}


def assert_all_floats_finite(value):
    if isinstance(value, float):
        assert math.isfinite(value)
    elif isinstance(value, dict):
        for item in value.values():
            assert_all_floats_finite(item)
    elif isinstance(value, list):
        for item in value:
            assert_all_floats_finite(item)


def test_analyst_scenarios_are_direct_ordered_anchors_with_explainable_zones():
    artifact, calls = build_sample()
    good = by_ticker(artifact)["GOOD"]

    assert good["method"]["kind"] == "analyst-consensus"
    assert good["method"]["fundamentalFairValue"] is False
    assert [row["case"] for row in good["scenarios"]] == ["bear", "base", "bull"]
    assert [row["value"] for row in good["scenarios"]] == [80.0, 120.0, 160.0]
    assert all(row["coverage"] == 8 for row in good["scenarios"])
    assert all(row["source"] == "Yahoo Finance analyst_price_targets" for row in good["scenarios"])
    assert good["dataQuality"]["level"] == "medium"
    assert good["dataQuality"]["buyMarginOfSafetyPct"] == 20.0
    assert good["zones"]["buy"]["low"] == 80.0
    assert good["zones"]["buy"]["high"] == 96.0
    assert good["zones"]["trim"]["low"] == 120.0
    assert good["zones"]["trim"]["high"] == 144.0
    assert good["officialFacts"]["facts"] == [
        {"label": "Revenue", "value": 1000, "unit": "USD million"}
    ]
    assert good["financialScreen"]["components"]["valuation"] == 75.0
    assert good["technicals"]["atr14"] is not None
    assert calls == [("GOOD", GENERATED_AT), ("NOCOV", GENERATED_AT)]


def test_fund_nav_and_no_coverage_fail_closed_without_invented_targets():
    artifact, _ = build_sample()
    rows = by_ticker(artifact)

    no_coverage = rows["NOCOV"]
    assert no_coverage["method"]["kind"] == "technical-only"
    assert no_coverage["scenarios"] == []
    assert no_coverage["zones"] == {"buy": None, "trim": None}
    assert no_coverage["gate"] == "WATCH"

    qqq = rows["QQQ"]
    assert qqq["classification"] == "fund"
    assert qqq["method"]["kind"] == "technical-only"
    assert qqq["scenarios"] == []
    assert qqq["method"]["fundamentalFairValue"] is False

    target_fund = rows["PLAN2065"]
    assert target_fund["method"]["kind"] == "NAV-only"
    assert target_fund["publicTicker"] is None
    assert target_fund["spot"] == {
        "value": 20.00,
        "currency": "USD",
        "asOf": PRICE_AS_OF,
        "source": "broker_position_snapshot",
    }
    assert target_fund["scenarios"] == []
    assert "VLXVX" not in json.dumps(artifact)


def test_coverage_excludes_options_and_includes_every_held_security():
    artifact, _ = build_sample()
    coverage = artifact["coverage"]

    assert coverage["heldNonOptionCount"] == 4
    assert coverage["includedCount"] == 4
    assert coverage["coveragePct"] == 100.0
    assert coverage["missingTickers"] == []
    assert coverage["methodCounts"] == {
        "analyst-consensus": 1,
        "technical-only": 2,
        "NAV-only": 1,
        "unsupported": 0,
    }
    assert set(by_ticker(artifact)) == {"GOOD", "NOCOV", "QQQ", "PLAN2065"}


def test_all_numbers_are_finite_and_all_ranges_are_ordered():
    artifact, _ = build_sample()
    assert_all_floats_finite(artifact)
    for row in artifact["securities"]:
        range_52w = row["technicals"]["range52Week"]
        if range_52w["low"] is not None:
            assert range_52w["low"] <= range_52w["high"]
        for zone in row["zones"].values():
            if zone is not None:
                assert zone["low"] <= zone["high"]
        estimates = row["analystEstimates"]
        if estimates["low"] is not None:
            assert estimates["low"] <= estimates["median"] <= estimates["high"]
    valuation.validate_artifact(artifact)


def test_bad_target_order_is_discarded_and_cannot_create_scenarios():
    normalized = valuation.normalize_analyst_estimates(
        {"current": 100, "low": 140, "median": 120, "high": 110, "coverage": 20},
        fetched_at=GENERATED_AT,
    )

    assert normalized["usableForScenarios"] is False
    assert normalized["low"] is None
    assert normalized["median"] is None
    assert normalized["high"] is None
    assert any("discarded" in item for item in normalized["limitations"])

    partial = valuation.normalize_analyst_estimates(
        {"current": 100, "low": 80, "high": 140, "coverage": 12},
        fetched_at=GENERATED_AT,
    )
    assert partial["usableForScenarios"] is False
    assert [partial[key] for key in ("low", "median", "high")] == [None, None, None]


def test_validator_rejects_any_target_not_directly_from_provider_anchor():
    artifact, _ = build_sample()
    good = by_ticker(artifact)["GOOD"]
    good["scenarios"][1]["value"] = 121.0

    with pytest.raises(ValueError, match="direct provider anchors"):
        valuation.validate_artifact(artifact)


def test_dates_are_iso_and_invalid_dates_fail_closed():
    artifact, _ = build_sample()
    assert artifact["asOf"] == AS_OF
    assert artifact["priceAsOf"] == PRICE_AS_OF
    assert artifact["generatedAt"] == GENERATED_AT
    for row in artifact["securities"]:
        if row["spot"]["asOf"]:
            valuation.dt.date.fromisoformat(row["spot"]["asOf"])
        if row["technicals"]["asOf"]:
            valuation.dt.date.fromisoformat(row["technicals"]["asOf"])

    dashboard, financial, prices, ohlc, deep_dives, funds = fixtures()
    with pytest.raises(ValueError, match="asOf must be an ISO date"):
        valuation.build_artifact(
            dashboard,
            financial_status=financial,
            prices_cache=prices,
            ohlc_cache=ohlc,
            company_deep_dives=deep_dives,
            fund_research=funds,
            as_of="08/14/2026",
            generated_at=GENERATED_AT,
        )

    with pytest.raises(ValueError, match="must not precede"):
        valuation.build_artifact(
            dashboard,
            financial_status=financial,
            prices_cache=prices,
            ohlc_cache=ohlc,
            company_deep_dives=deep_dives,
            fund_research=funds,
            as_of="2026-08-12",
            generated_at=GENERATED_AT,
        )


def test_newer_complete_financial_inventory_covers_scores_and_omitted_funds():
    dashboard, _, prices, ohlc, deep_dives, funds = fixtures()
    dashboard["summary"]["priceAsOf"] = "2026-08-12"
    dashboard["stocks"] = [row for row in dashboard["stocks"] if row.get("sym") == "QQQ"]
    financial = {
        "asOfDate": PRICE_AS_OF,
        "portfolioAsOf": {"priceAsOf": PRICE_AS_OF},
        "selection": {"mode": "all-held", "selectedPortfolioWeightPct": 100.0},
        "scores": [{
            "ticker": "NEW",
            "name": "NEW COMPANY",
            "assetClass": "个股",
            "shares": 2,
            "value": 200,
            "portfolioWeightPct": 20,
            "dataConfidenceScore": 80,
            "components": {},
            "metrics": {},
        }],
        "omitted": [
            {"ticker": "QQQ", "name": "INVESCO QQQ TR", "assetClass": "宽基指数ETF", "value": 220, "portfolioWeightPct": 22},
            {"ticker": "PLAN2065", "name": "VANGUARD TARGET 2065", "assetClass": "目标日期基金", "value": 50.00, "portfolioWeightPct": 5.0},
        ],
    }
    prices["NEW"] = price_series(50)

    artifact = valuation.build_artifact(
        dashboard,
        financial_status=financial,
        prices_cache=prices,
        ohlc_cache=ohlc,
        company_deep_dives=deep_dives,
        fund_research=funds,
        as_of=AS_OF,
        generated_at=GENERATED_AT,
    )

    assert set(by_ticker(artifact)) == {"NEW", "QQQ", "PLAN2065"}
    assert artifact["holdingSnapshot"]["supplementedFromFinancialStatus"] is True
    assert artifact["coverage"]["heldNonOptionCount"] == 3


def test_generate_from_files_writes_strict_json(tmp_path):
    dashboard, financial, prices, ohlc, deep_dives, funds = fixtures()
    dashboard_path = tmp_path / "dashboard.html"
    dashboard_path.write_text(
        "<script>const DATA = " + json.dumps(dashboard) + ";</script>",
        encoding="utf-8",
    )
    inputs = {}
    for name, payload in (
        ("financial", financial),
        ("prices", prices),
        ("ohlc", ohlc),
        ("deep", deep_dives),
        ("funds", funds),
    ):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        inputs[name] = path
    output = tmp_path / "portfolio_valuation.json"

    artifact = valuation.generate_from_files(
        dashboard_path=dashboard_path,
        output_path=output,
        as_of=AS_OF,
        generated_at=GENERATED_AT,
        financial_status_path=inputs["financial"],
        prices_path=inputs["prices"],
        ohlc_path=inputs["ohlc"],
        deep_dives_path=inputs["deep"],
        fund_research_path=inputs["funds"],
    )

    written = json.loads(output.read_text(encoding="utf-8"), parse_constant=valuation._reject_constant)
    assert written == artifact
    assert output.stat().st_mode & 0o777 == 0o600


def test_cli_exposes_required_arguments():
    args = valuation.parse_args([
        "--dashboard", "example.html",
        "--as-of", AS_OF,
        "--output", "valuation.json",
        "--allow-network",
    ])

    assert args.dashboard == Path("example.html")
    assert args.as_of == AS_OF
    assert args.output == Path("valuation.json")
    assert args.allow_network is True


def test_space_exploration_listing_respects_ticker_and_effective_date():
    row = {"sym": "SPCX", "name": "Space Expl Technologies Corp Cl A"}
    assert valuation._classification(row, None, "2026-06-11") == "private_security"
    assert valuation._classification(row, None, "2026-06-12") == "operating_company"
    assert valuation._classification(dict(row, sym="UNLISTED"), None, "2026-11-30") == "private_security"


def test_old_nav_cannot_override_the_latest_broker_price():
    dashboard, financial, prices, ohlc, dives, funds = fixtures()
    funds["funds"][-1]["brokerNav"]["asOfDate"] = "2025-01-02"
    result = valuation.build_artifact(dashboard, financial_status=financial,
        prices_cache=prices, ohlc_cache=ohlc, company_deep_dives=dives,
        fund_research=funds, as_of=AS_OF, generated_at=GENERATED_AT)
    fund = by_ticker(result)["PLAN2065"]
    assert fund["method"]["kind"] == "unsupported"
    assert fund["spot"]["source"] == "portfolio holding snapshot"
    assert fund["publicTicker"] is None
