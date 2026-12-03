import json

import pandas as pd

from scripts import memory_evidence as evidence, memory_flow
from scripts import aics_tool as aics


def test_etf_ingest_preserves_missing_zero_and_historical_balances():
    prices = {"code": "TEST", "nm": "fund", "d": [20261130, 20261201], "n": [1.0, 2.0]}
    flows = {"nm": "fund", "d": [20261201], "v": [0]}
    page = (f'<script data-series>{json.dumps(prices)}</script><script data-flow>{json.dumps(flows)}</script>'
            '2026.12.01 기준 순자산총액 <th>상장주식수</th><td title="100주"></td>'
            '<span>순자산총액</span><span title="200원"></span>')
    result = evidence.parse_fund_page(page, "TEST")
    assert "listedUnits" not in result[0] and "estimatedNetFlowKrw" not in result[0]
    assert result[1]["estimatedNetFlowKrw"] == 0 and result[1]["listedUnits"] == 100
    historical = [{"date": "2026-11-30", "listedUnits": 80}]
    assert evidence.merge_rows(historical, result)[0]["listedUnits"] == 80
    assert "listedUnits" not in evidence.parse_fund_page(page.replace("12.01 기준", "11.30 기준"), "TEST")[-1]


def test_supplemental_credit_obeys_publication_and_observation_cutoffs():
    early = evidence.evidence_coverage({}, "2026-08-27")
    assert not early["issueCredit"]
    later = evidence.evidence_coverage({}, "2026-11-30")
    assert any(r["date"] == "2026-06-19" for r in later["issueCredit"])
    assert all(r["last"] <= "2026-08-27" for r in early["issueShares"])
    assert later["signedDealerInventory"] == "unavailable"


def test_old_market_margin_cannot_confirm_current_clearing():
    credit = [{"date": "2026-07-30", "marginCreditTotalMillionKrw": 200},
              {"date": "2026-07-31", "marginCreditTotalMillionKrw": 100}]
    funds = [{"date": r["date"], "customerDepositMillionKrw": 300} for r in credit]
    summary = memory_flow.kofia_leverage_summary(credit, funds, "2026-12-01")
    assert summary["current"] is False and summary["marketWideCreditClearingConfirmed"] is None


def test_outcome_backfill_enters_after_publication_on_first_shared_close():
    days = pd.bdate_range("2026-07-01", periods=32)
    tickers = list("ABCDE")
    prices = pd.DataFrame({t: range(100, 132) for t in [*tickers, "SOXX"]}, index=days, dtype=float)
    prices.loc[days[3], "A"] = float("nan")
    prices.loc[days[9], "E"] = float("nan")
    snap = {"marketDataAsOf": "2026-07-01", "generatedAt": "2026-07-03T18:00:00-04:00",
            "scores": [{"ticker": t, "finalInvestmentScore": 80, "market": {"currency": "USD"}} for t in tickers]}
    result = aics.backfill_signal_outcomes([snap], prices, days[-1].date().isoformat())
    obs = result["signals"][0]
    assert obs["entryDate"] == days[4].date().isoformat()
    assert "5" not in obs["returns"] and obs["returns"]["21"] == round(100 * 21 / 104, 3)
    assert obs["status"] == "missing_exit_marks"
    early = aics.backfill_signal_outcomes([snap], prices, "2026-07-03")["signals"][0]
    assert early["status"] == "pending_entry"


def test_reported_share_count_is_independent_of_available_net_assets():
    coverage = evidence.evidence_coverage({}, "2026-11-30")
    for fund in coverage["funds"]:
        assert fund["balanceDays"] == 1 and fund["balanceAsOf"] == "2026-11-30"
        assert fund["assetDays"] == 0 and fund["assetsAsOf"] is None


def test_rounded_kofia_tables_fill_gaps_and_preserve_official_observations():
    headings = "<tr>" + "".join(f"<th>{title}</th>" for title in evidence.MARKET_COLUMNS) + "</tr>"
    columns = ("87.68조 원", "24.76조 원", "9,502억 원", "46억 원", "19.1조 원", "5.66조 원", "0.4%")
    def table(day):
        values = "".join(f"<td>{v}</td>" for v in columns)
        return f'<table class="funds-table">{headings}<tr><th>{day}</th>{values}</tr></table>'
    page = table("2026-11-30") + table("2026-11-27")
    class Response:
        content = page.encode()
        def raise_for_status(self):
            pass
    class Session:
        def get(self, url, timeout):
            return Response()
    official = {"date": "2026-11-27", "marginCreditTotalMillionKrw": 24761000}
    cache = {"kofiaLeverage": {"credit": [official]}}
    evidence.refresh_market_history(cache, Session(), {})
    credit, funds = (cache["kofiaLeverage"][k] for k in ("credit", "funds"))
    assert credit[0] == official and credit[1]["marginCreditTotalMillionKrw"] == 24760000
    assert funds[-1]["forcedLiquidationMillionKrw"] == 4600
