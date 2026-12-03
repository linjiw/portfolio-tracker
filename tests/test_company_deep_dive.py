import copy
import json
import tempfile
import unittest
from pathlib import Path

from scripts import company_deep_dive as deep


ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "data" / "company_deep_dives" / "asml.json"
SCHEMA = ROOT / "data" / "company_deep_dive.schema.json"


class CompanyDeepDiveTests(unittest.TestCase):
    def setUp(self):
        self.seed = json.loads(SEED.read_text(encoding="utf-8"))

    def test_asml_seed_is_research_only_evidence_linked_and_complete(self):
        validated = deep.validate_company(copy.deepcopy(self.seed), label="asml")

        self.assertEqual(1, validated["schemaVersion"])
        self.assertEqual("2026-08-13", validated["market"]["asOfDate"])
        self.assertEqual("2026-08-14T04:09:08Z", validated["researchAsOf"])
        self.assertTrue(validated["researchOnly"])
        self.assertFalse(validated["decisionGrade"])
        self.assertFalse(validated["market"]["priceIncluded"])
        self.assertEqual(
            {"upstream", "downstream", "complement", "substitute"},
            {row["layer"] for row in validated["relationships"]},
        )
        self.assertEqual(
            {"bull", "base", "bear"},
            {row["case"] for row in validated["scenarios"]},
        )
        kpis = {row["id"]: row for row in validated["kpis"]}
        self.assertEqual(11500.0, kpis["kpi_q3_sales_midpoint"]["value"])
        self.assertEqual(14406.6, kpis["kpi_q4_sales_implied"]["value"])

    def test_json_schema_accepts_the_seed(self):
        try:
            import jsonschema
        except ModuleNotFoundError:  # pragma: no cover - standard test dependency
            self.skipTest("jsonschema is not installed")
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)
        jsonschema.Draft202012Validator(
            schema, format_checker=jsonschema.FormatChecker()
        ).validate(self.seed)

    def test_rejects_non_https_source_and_bad_enums(self):
        bad_url = copy.deepcopy(self.seed)
        bad_url["sources"][0]["url"] = "http://example.com/not-allowed"
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            deep.validate_company(bad_url)

        bad_layer = copy.deepcopy(self.seed)
        bad_layer["relationships"][0]["layer"] = "customer-ish"
        with self.assertRaisesRegex(ValueError, "layer must be one of"):
            deep.validate_company(bad_layer)

        bad_timestamp = copy.deepcopy(self.seed)
        bad_timestamp["researchAsOf"] = "2026-07-15T05:00:00"
        with self.assertRaisesRegex(ValueError, "UTC"):
            deep.validate_company(bad_timestamp)

    def test_rejects_duplicate_ids_unknown_refs_and_uncited_items(self):
        duplicate = copy.deepcopy(self.seed)
        duplicate["kpis"][1]["id"] = duplicate["kpis"][0]["id"]
        with self.assertRaisesRegex(ValueError, "duplicate ID"):
            deep.validate_company(duplicate)

        unknown = copy.deepcopy(self.seed)
        unknown["risks"][0]["evidenceIds"] = ["ev_does_not_exist"]
        with self.assertRaisesRegex(ValueError, "unknown evidence IDs"):
            deep.validate_company(unknown)

        uncited = copy.deepcopy(self.seed)
        uncited["opportunities"][0]["evidenceIds"] = []
        with self.assertRaisesRegex(ValueError, "at least one ID"):
            deep.validate_company(uncited)

    def test_rejects_unreferenced_evidence_and_sources(self):
        extra_evidence = copy.deepcopy(self.seed)
        extra_evidence["evidence"].append({
            "id": "ev_orphan",
            "type": "reported_fact",
            "claim": "A valid-looking but unused claim.",
            "sourceIds": ["src_q2_release"],
            "locator": "Test only",
        })
        with self.assertRaisesRegex(ValueError, "unreferenced evidence"):
            deep.validate_company(extra_evidence)

        extra_source = copy.deepcopy(self.seed)
        extra_source["sources"].append({
            "id": "src_orphan",
            "title": "Unused source",
            "url": "https://example.com/unused-source",
            "publisher": "Example",
            "publishedAt": "2026-07-15",
            "type": "counterparty_release",
        })
        with self.assertRaisesRegex(ValueError, "unreferenced source"):
            deep.validate_company(extra_source)

    def test_producer_writes_aggregate_json_and_markdown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            seed_dir = root / "seeds"
            seed_dir.mkdir()
            (seed_dir / "asml.json").write_text(
                json.dumps(self.seed), encoding="utf-8"
            )
            artifact = deep.build_artifact(
                seed_dir, generated_at="2026-08-08T03:00:00Z"
            )
            out = root / "company_deep_dives.json"
            report = root / "company_deep_dives_report.md"
            deep.write_artifacts(artifact, out, report)

            written = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual("2026-08-13", written["asOfDate"])
            self.assertEqual("2026-08-14T04:09:08Z", written["researchAsOf"])
            self.assertEqual(1, written["summary"]["companyCount"])
            self.assertEqual(29, written["summary"]["evidenceCount"])
            self.assertEqual(1, len(written["companies"]))
            self.assertNotIn("sources", written["companies"][0])
            self.assertTrue(written["sources"])
            rendered = report.read_text(encoding="utf-8")
            self.assertIn("ASML Holding N.V.", rendered)
            self.assertIn("### Ecosystem map", rendered)
            self.assertIn("### Scenarios", rendered)
            self.assertIn("Research-only", rendered)

    def test_portfolio_coverage_excludes_funds_and_matches_aliases(self):
        company = copy.deepcopy(self.seed)
        company["ticker"] = "TSM"
        company["aliases"] = ["TSMC", "2330.TW"]
        payload = {
            "summary": {"priceAsOf": "2026-08-07"},
            "stocks": [
                {"sym": "TSM", "name": "TAIWAN SEMICONDUCTOR ADR", "held": True},
                {"sym": "NVDA", "name": "NVIDIA CORP", "held": True},
                {"sym": "QQQ", "name": "INVESCO QQQ TR", "assetClass": "宽基指数ETF", "held": True},
                {"sym": "02315N857", "name": "02315N857", "assetClass": "个股", "held": True},
                {"sym": "PLAN2065", "name": "VANGUARD TARGET 2065", "assetClass": "个股", "held": True},
            ],
            "financialStatus": {"omitted": [{"ticker": "QQQ"}]},
        }

        coverage = deep.audit_held_company_coverage(payload, [company])

        self.assertEqual(["TSM"], coverage["coveredHeldCompanyTickers"])
        self.assertEqual(["NVDA"], coverage["missingHeldCompanyTickers"])
        self.assertEqual(["02315N857", "PLAN2065", "QQQ"], coverage["heldFundTickers"])
        self.assertEqual(50.0, coverage["coveragePct"])


if __name__ == "__main__":
    unittest.main()


def test_report_check_uses_published_quarters_and_comparable_currency():
    from datetime import date
    from scripts.held_company_reports import reported_quarters

    latest = {"date": "2026-09-26", "filingDate": "2026-10-20", "period": "Q3",
              "reportedCurrency": "USD", "revenue": 110, "operatingIncome": 22}
    prior = dict(latest, date="2025-09-27", filingDate="2025-10-24", revenue=100)
    future = dict(latest, date="2026-10-31", filingDate="2026-12-10", revenue=999)
    cutoff = date(2026, 11, 30)
    report = reported_quarters([future, prior, latest], cutoff)
    assert report["periodEnd"] == latest["date"]
    assert round(report["revenueYoYPct"], 2) == 10
    assert report["operatingMarginPct"] == 20
    assert reported_quarters([latest, dict(prior, reportedCurrency="EUR")], cutoff)["revenueYoYPct"] is None
