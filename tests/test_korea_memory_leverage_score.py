import csv
import datetime as dt
import json
import pathlib
import tempfile
import unittest
import xml.etree.ElementTree as ET

import pandas as pd

from scripts import korea_memory_leverage_score as leverage


AS_OF = dt.date(2026, 7, 24)


def _price_rows(
    *,
    start: str = "2025-06-02",
    periods: int = 300,
    stress: bool = False,
    leverage_multiplier: float = 1.0,
) -> list[dict]:
    dates = pd.bdate_range(start=start, periods=periods)
    close = 100.0
    rows = []
    for index, stamp in enumerate(dates):
        prior = close
        daily_return = 0.0005
        if stress and index >= periods - 18:
            daily_return = (-0.035 if index % 2 == 0 else -0.012) * leverage_multiplier
        close = max(1.0, close * (1.0 + daily_return))
        spread = 0.012 if not stress or index < periods - 18 else 0.045 * leverage_multiplier
        rows.append({
            "date": stamp.date().isoformat(),
            "open": round(prior, 6),
            "high": round(max(prior, close) * (1.0 + spread), 6),
            "low": round(min(prior, close) * (1.0 - spread), 6),
            "close": round(close, 6),
            "volume": 1_000_000 if not stress or index < periods - 18 else 4_000_000,
        })
    return rows


def _kofia_rows(*, stress: bool = False, periods: int = 300) -> dict:
    dates = pd.bdate_range(start="2025-06-02", periods=periods)
    credit_rows = []
    funds_rows = []
    for index, stamp in enumerate(dates):
        credit = 30_000_000.0 + index * 5_000.0
        deposits = 110_000_000.0 + index * 10_000.0
        if stress and index >= periods - 35:
            # Enter the stress window crowded, then force a visible credit unwind.
            credit = 43_000_000.0 - (index - (periods - 35)) * 420_000.0
            deposits = 88_000_000.0 - (index - (periods - 35)) * 180_000.0
        credit_rows.append({
            "date": stamp.date().isoformat(),
            "marginCreditTotalMillionKrw": round(credit, 3),
            "marginCreditKospiMillionKrw": round(credit * 0.78, 3),
        })
        funds_rows.append({
            "date": stamp.date().isoformat(),
            "customerDepositMillionKrw": round(deposits, 3),
        })
    return {"credit": credit_rows, "funds": funds_rows}


def sample_cache(*, stress: bool = False) -> dict:
    prices = {
        "000660.KS": _price_rows(stress=stress),
        "005930.KS": _price_rows(stress=stress),
        "^KS11": _price_rows(stress=stress),
        "0193T0.KS": _price_rows(stress=stress, leverage_multiplier=1.35),
        "0195S0.KS": _price_rows(stress=stress, leverage_multiplier=1.35),
        "0192L0.KS": _price_rows(stress=stress, leverage_multiplier=1.35),
    }
    return {
        "schemaVersion": 1,
        "updatedAt": "2026-07-24T16:00:00+09:00",
        "priceHistory": prices,
        "kofiaLeverage": _kofia_rows(stress=stress),
        "fetchErrors": {},
    }


class KoreaMemoryLeverageScoreTests(unittest.TestCase):
    def test_midrank_percentile_handles_ties_without_phantom_observation(self):
        self.assertEqual(50.0, leverage.midrank_percentile(2.0, [1.0, 2.0, 3.0]))
        self.assertEqual(50.0, leverage.midrank_percentile(2.0, [1.0, 2.0, 2.0, 3.0]))
        self.assertIsNone(leverage.midrank_percentile(None, [1.0, 2.0]))
        self.assertIsNone(leverage.midrank_percentile(2.0, []))

    def test_rolling_percentile_is_point_in_time_and_does_not_see_future(self):
        base = pd.Series([float(value) for value in range(1, 31)])
        extended = pd.concat([base, pd.Series([10_000.0, -10_000.0])], ignore_index=True)
        before = leverage.rolling_midrank(base, window=20, min_periods=5)
        after = leverage.rolling_midrank(extended, window=20, min_periods=5)
        self.assertEqual(before.iloc[-1], after.iloc[29])
        self.assertGreater(after.iloc[30], 95.0)

    def test_stress_fixture_scores_higher_than_calm_fixture(self):
        calm = leverage.build_score_document(
            sample_cache(stress=False), AS_OF,
            generated_at="2026-07-24T23:00:00+00:00",
        )
        stressed = leverage.build_score_document(
            sample_cache(stress=True), AS_OF,
            generated_at="2026-07-24T23:00:00+00:00",
        )

        self.assertEqual("PASS", calm["latest"]["dataQuality"]["status"])
        self.assertEqual("PASS", stressed["latest"]["dataQuality"]["status"])
        self.assertLess(calm["latest"]["score"], stressed["latest"]["score"])
        self.assertGreater(stressed["latest"]["components"]["equityDrawdown"]["score"], 50)
        self.assertGreater(stressed["latest"]["components"]["deleveraging"]["score"], 50)
        self.assertGreaterEqual(stressed["latest"]["percentile126d"], 80)
        self.assertGreaterEqual(stressed["latest"]["score"], 0)
        self.assertLessEqual(stressed["latest"]["score"], 100)

    def test_missing_leverage_sources_blocks_instead_of_zero_imputation(self):
        cache = sample_cache(stress=True)
        cache["kofiaLeverage"] = {}
        for symbol in leverage.LEVERAGED_ETF_SYMBOLS:
            cache["priceHistory"].pop(symbol)

        document = leverage.build_score_document(
            cache, AS_OF, generated_at="2026-07-24T23:00:00+00:00",
        )

        latest = document["latest"]
        self.assertEqual("BLOCK", latest["dataQuality"]["status"])
        self.assertIsNone(latest["score"])
        self.assertEqual(0.5, latest["dataQuality"]["weightCoverage"])
        self.assertIsNone(latest["components"]["marginCrowding"]["score"])
        self.assertIsNone(latest["components"]["leveragedProductPain"]["score"])
        self.assertIn("insufficient available component weight", latest["dataQuality"]["reasons"])

    def test_partial_core_price_coverage_is_warned_but_not_silently_blocked(self):
        cache = sample_cache(stress=True)
        cache["priceHistory"].pop("005930.KS")
        for symbol in leverage.LEVERAGED_ETF_SYMBOLS:
            cache["priceHistory"].pop(symbol)

        document = leverage.build_score_document(
            cache, AS_OF, generated_at="2026-07-24T23:00:00+00:00",
        )

        latest = document["latest"]
        self.assertEqual("WARN", latest["dataQuality"]["status"])
        self.assertIsNotNone(latest["score"])
        self.assertAlmostEqual(0.9, latest["dataQuality"]["weightCoverage"])
        self.assertIn("missing core price series: 005930.KS", latest["dataQuality"]["reasons"])

    def test_document_is_six_months_only_and_reproducible(self):
        cache = sample_cache(stress=True)
        first = leverage.build_score_document(
            cache, AS_OF, generated_at="2026-07-24T23:00:00+00:00",
        )
        second = leverage.build_score_document(
            cache, AS_OF, generated_at="2026-07-24T23:00:00+00:00",
        )
        self.assertEqual(first, second)
        dates = [dt.date.fromisoformat(row["date"]) for row in first["timeSeries"]]
        self.assertGreaterEqual(min(dates), dt.date(2026, 1, 24))
        self.assertLessEqual(max(dates), AS_OF)
        self.assertEqual(AS_OF.isoformat(), first["asOf"])
        self.assertTrue(first["researchOnly"])
        self.assertFalse(first["decisionGrade"])
        self.assertIn("change1d", first["latest"])
        self.assertIn("change5d", first["latest"])
        self.assertIn("sixMonthPeak", first["latest"])

    def test_json_csv_and_svg_outputs_are_strict_and_parseable(self):
        document = leverage.build_score_document(
            sample_cache(stress=True), AS_OF,
            generated_at="2026-07-24T23:00:00+00:00",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            json_path = root / "score.json"
            csv_path = root / "daily.csv"
            svg_path = root / "plot.svg"
            report_path = root / "daily_report.md"
            leverage.write_outputs(
                document, json_path, csv_path, svg_path, report_path,
            )

            parsed = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(document["latest"]["score"], parsed["latest"]["score"])
            with csv_path.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(document["timeSeries"]), len(rows))
            self.assertIn("score", rows[-1])
            svg_text = svg_path.read_text(encoding="utf-8")
            ET.fromstring(svg_text)
            self.assertTrue(svg_text.startswith("<svg"))
            self.assertNotIn("nan", svg_text.lower())
            self.assertIn("Korea Memory Leverage Pressure", svg_text)
            report_text = report_path.read_text(encoding="utf-8")
            self.assertIn("Daily Report", report_text)
            self.assertIn("Current Score", report_text)
            self.assertIn(str(document["asOf"]), report_text)


if __name__ == "__main__":
    unittest.main()
