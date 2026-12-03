#!/usr/bin/env python3
"""Build evidence-linked, research-only company deep-dive artifacts.

Seed dossiers live under ``data/company_deep_dives``.  This event-driven
producer validates their research contract and evidence graph, deduplicates
canonical sources, and writes a compact JSON artifact plus a Markdown review.
It deliberately contains no live-price fetch or trading recommendation layer;
the dashboard joins portfolio and valuation overlays at render time.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import math
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

try:
    from scripts.artifact_io import atomic_write_json, atomic_write_text
    from scripts.held_company_reports import collect_reports
    from scripts.dashboard_payload import read_dashboard_payload
except ModuleNotFoundError:  # direct ``python scripts/company_deep_dive.py``
    from artifact_io import atomic_write_json, atomic_write_text
    from held_company_reports import collect_reports
    from dashboard_payload import read_dashboard_payload


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT_DIR = ROOT / "data" / "company_deep_dives"
DEFAULT_OUT = ROOT / "output" / "company_deep_dives.json"
DEFAULT_REPORT = ROOT / "output" / "company_deep_dives_report.md"

SCHEMA_VERSION = 1
EVIDENCE_TYPES = {"reported_fact", "management_statement", "analyst_inference"}
SOURCE_TYPES = {
    "issuer_results", "issuer_presentation", "issuer_transcript",
    "issuer_annual_report", "issuer_story", "counterparty_filing",
    "counterparty_release", "product_documentation",
}
THESIS_STATUSES = {"upgraded", "supported", "watch", "challenged", "invalidated"}
CONFIDENCE_LEVELS = {"low", "medium", "high"}
HORIZONS = {"near", "medium", "long"}
RELATIONSHIP_LAYERS = {"upstream", "downstream", "complement", "substitute"}
SUBSTITUTION_LEVELS = {"low", "medium", "high", "not_applicable"}
SCENARIO_CASES = {"bull", "base", "bear"}
MONITORING_GROUPS = ("catalysts", "invalidationSignals", "openQuestions")
KNOWN_FUND_SYMBOLS = {
    "02315N857", "HBMX", "QQQ", "RAM", "SOXQ", "SPMO", "TQQQ", "VOO",
}
FUND_NAME_HINTS = (
    " ETF", "EXCHANGE-TRADED", "INDEX FUND", "INDEX FUNDS", "INVESCO QQQ",
    "VANGUARD INDEX", "VANGUARD TARGET 2065", "VANGUARD TARGET RETIREMENT 2065",
    "ETF OPPORTUNITIES", "PROSHARES", "ROUNDHILL T-REX",
)


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant {value}")


def _finite_tree(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite_tree(item) for item in value.values())
    if isinstance(value, list):
        return all(_finite_tree(item) for item in value)
    return True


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


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _rows(value: Any, field: str) -> list[dict]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    if not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{field} must contain objects")
    return value


def _enum(value: Any, allowed: set[str], field: str) -> str:
    if value not in allowed:
        raise ValueError(f"{field} must be one of {sorted(allowed)}")
    return str(value)


def _id_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} must contain at least one ID")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{field} contains an invalid ID")
    if len(value) != len(set(value)):
        raise ValueError(f"{field} contains duplicate IDs")
    return value


def _register_id(item: dict, field: str, seen: set[str]) -> str:
    item_id = _text(item.get("id"), f"{field}.id")
    if item_id in seen:
        raise ValueError(f"duplicate ID {item_id!r}")
    seen.add(item_id)
    return item_id


def _validate_citations(
    item: dict,
    field: str,
    evidence_ids: set[str],
    referenced_evidence: set[str],
) -> None:
    ids = _id_list(item.get("evidenceIds"), f"{field}.evidenceIds")
    missing = sorted(set(ids) - evidence_ids)
    if missing:
        raise ValueError(f"{field} references unknown evidence IDs: {', '.join(missing)}")
    referenced_evidence.update(ids)


def validate_company(doc: Any, *, label: str = "company deep dive") -> dict:
    """Validate one seed dossier and return it unchanged.

    Validation is intentionally dependency-free so the producer can run in the
    same minimal environment as the rest of the local tracker.
    """
    if not isinstance(doc, dict):
        raise ValueError(f"{label} must be a JSON object")
    if not _finite_tree(doc):
        raise ValueError(f"{label} contains a non-finite number")
    if doc.get("schemaVersion") != SCHEMA_VERSION:
        raise ValueError(f"{label}.schemaVersion must be {SCHEMA_VERSION}")
    company_id = _text(doc.get("companyId"), f"{label}.companyId")
    _text(doc.get("ticker"), f"{label}.ticker")
    _text(doc.get("name"), f"{label}.name")
    aliases = doc.get("aliases")
    if not isinstance(aliases, list) or any(not isinstance(item, str) for item in aliases):
        raise ValueError(f"{label}.aliases must be a list of strings")
    if len(aliases) != len(set(aliases)):
        raise ValueError(f"{label}.aliases contains duplicates")

    research_time = _utc_timestamp(doc.get("researchAsOf"), f"{label}.researchAsOf")
    market = doc.get("market")
    if not isinstance(market, dict):
        raise ValueError(f"{label}.market must be an object")
    market_date = _date(market.get("asOfDate"), f"{label}.market.asOfDate")
    _text(market.get("currency"), f"{label}.market.currency")
    if market.get("priceIncluded") is not False:
        raise ValueError(f"{label}.market.priceIncluded must be false")
    if market_date > research_time.date():
        raise ValueError(f"{label}.market.asOfDate cannot follow researchAsOf")
    if doc.get("researchOnly") is not True or doc.get("decisionGrade") is not False:
        raise ValueError(f"{label} must be researchOnly=true and decisionGrade=false")
    _text(doc.get("headline"), f"{label}.headline")

    sources = _rows(doc.get("sources"), f"{label}.sources")
    source_ids: set[str] = set()
    source_urls: set[str] = set()
    all_ids: set[str] = set()
    for index, source in enumerate(sources):
        field = f"{label}.sources[{index}]"
        source_id = _register_id(source, field, all_ids)
        source_ids.add(source_id)
        _text(source.get("title"), f"{field}.title")
        _text(source.get("publisher"), f"{field}.publisher")
        _enum(source.get("type"), SOURCE_TYPES, f"{field}.type")
        published = source.get("publishedAt")
        if published is not None:
            _date(published, f"{field}.publishedAt")
        url = _text(source.get("url"), f"{field}.url")
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError(f"{field}.url must be an HTTPS URL")
        if url in source_urls:
            raise ValueError(f"duplicate canonical source URL {url!r}")
        source_urls.add(url)

    evidence = _rows(doc.get("evidence"), f"{label}.evidence")
    evidence_ids: set[str] = set()
    referenced_sources: set[str] = set()
    for index, item in enumerate(evidence):
        field = f"{label}.evidence[{index}]"
        evidence_id = _register_id(item, field, all_ids)
        evidence_ids.add(evidence_id)
        _enum(item.get("type"), EVIDENCE_TYPES, f"{field}.type")
        _text(item.get("claim"), f"{field}.claim")
        _text(item.get("locator"), f"{field}.locator")
        ids = _id_list(item.get("sourceIds"), f"{field}.sourceIds")
        missing = sorted(set(ids) - source_ids)
        if missing:
            raise ValueError(f"{field} references unknown source IDs: {', '.join(missing)}")
        referenced_sources.update(ids)

    thesis = doc.get("thesis")
    if not isinstance(thesis, dict):
        raise ValueError(f"{label}.thesis must be an object")
    _enum(thesis.get("status"), THESIS_STATUSES, f"{label}.thesis.status")
    _enum(thesis.get("confidence"), CONFIDENCE_LEVELS, f"{label}.thesis.confidence")
    for key in ("summary", "baseCase", "keyOpportunity", "keyRisk"):
        _text(thesis.get(key), f"{label}.thesis.{key}")
    referenced_evidence: set[str] = set()
    _validate_citations(thesis, f"{label}.thesis", evidence_ids, referenced_evidence)

    snapshots = _rows(doc.get("financialSnapshots"), f"{label}.financialSnapshots")
    for index, item in enumerate(snapshots):
        field = f"{label}.financialSnapshots[{index}]"
        _register_id(item, field, all_ids)
        _text(item.get("period"), f"{field}.period")
        _text(item.get("label"), f"{field}.label")
        _enum(item.get("kind"), {"reported", "derived"}, f"{field}.kind")
        metrics = _rows(item.get("metrics"), f"{field}.metrics")
        if not metrics:
            raise ValueError(f"{field}.metrics must not be empty")
        for metric_index, metric in enumerate(metrics):
            metric_field = f"{field}.metrics[{metric_index}]"
            _register_id(metric, metric_field, all_ids)
            _text(metric.get("label"), f"{metric_field}.label")
            _text(metric.get("unit"), f"{metric_field}.unit")
            value = metric.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ValueError(f"{metric_field}.value must be a number or string")
        _validate_citations(item, field, evidence_ids, referenced_evidence)

    kpis = _rows(doc.get("kpis"), f"{label}.kpis")
    for index, item in enumerate(kpis):
        field = f"{label}.kpis[{index}]"
        _register_id(item, field, all_ids)
        for key in ("label", "unit", "period", "comparison"):
            _text(item.get(key), f"{field}.{key}")
        value = item.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(f"{field}.value must be a number or string")
        _validate_citations(item, field, evidence_ids, referenced_evidence)

    guidance = _rows(doc.get("guidanceBridge"), f"{label}.guidanceBridge")
    for index, item in enumerate(guidance):
        field = f"{label}.guidanceBridge[{index}]"
        _register_id(item, field, all_ids)
        for key in ("label", "unit", "interpretation"):
            _text(item.get(key), f"{field}.{key}")
        if item.get("current") in (None, ""):
            raise ValueError(f"{field}.current is required")
        _validate_citations(item, field, evidence_ids, referenced_evidence)

    for group in ("opportunities", "risks"):
        rows = _rows(doc.get(group), f"{label}.{group}")
        for index, item in enumerate(rows):
            field = f"{label}.{group}[{index}]"
            _register_id(item, field, all_ids)
            for key in ("title", "mechanism", "invalidation"):
                _text(item.get(key), f"{field}.{key}")
            _enum(item.get("horizon"), HORIZONS, f"{field}.horizon")
            indicators = item.get("indicators")
            if not isinstance(indicators, list) or not indicators:
                raise ValueError(f"{field}.indicators must be a non-empty list")
            for indicator_index, indicator in enumerate(indicators):
                _text(indicator, f"{field}.indicators[{indicator_index}]")
            _validate_citations(item, field, evidence_ids, referenced_evidence)

    relationships = _rows(doc.get("relationships"), f"{label}.relationships")
    for index, item in enumerate(relationships):
        field = f"{label}.relationships[{index}]"
        _register_id(item, field, all_ids)
        _enum(item.get("layer"), RELATIONSHIP_LAYERS, f"{field}.layer")
        _enum(item.get("substitutionDifficulty"), SUBSTITUTION_LEVELS,
              f"{field}.substitutionDifficulty")
        _enum(item.get("confidence"), CONFIDENCE_LEVELS, f"{field}.confidence")
        for key in ("role", "dependency", "opportunity", "risk"):
            _text(item.get(key), f"{field}.{key}")
        counterparty = item.get("counterparty")
        if not isinstance(counterparty, dict):
            raise ValueError(f"{field}.counterparty must be an object")
        _text(counterparty.get("companyId"), f"{field}.counterparty.companyId")
        _text(counterparty.get("name"), f"{field}.counterparty.name")
        if not isinstance(counterparty.get("public"), bool):
            raise ValueError(f"{field}.counterparty.public must be boolean")
        ticker = counterparty.get("ticker")
        if ticker is not None:
            _text(ticker, f"{field}.counterparty.ticker")
        _validate_citations(item, field, evidence_ids, referenced_evidence)

    scenarios = _rows(doc.get("scenarios"), f"{label}.scenarios")
    cases: set[str] = set()
    for index, item in enumerate(scenarios):
        field = f"{label}.scenarios[{index}]"
        _register_id(item, field, all_ids)
        case = _enum(item.get("case"), SCENARIO_CASES, f"{field}.case")
        if case in cases:
            raise ValueError(f"duplicate scenario case {case!r}")
        cases.add(case)
        for key in ("title", "implications"):
            _text(item.get(key), f"{field}.{key}")
        for key in ("conditions", "indicators"):
            values = item.get(key)
            if not isinstance(values, list) or not values:
                raise ValueError(f"{field}.{key} must be a non-empty list")
            for value_index, value in enumerate(values):
                _text(value, f"{field}.{key}[{value_index}]")
        _validate_citations(item, field, evidence_ids, referenced_evidence)
    if cases != SCENARIO_CASES:
        raise ValueError(f"{label}.scenarios must include bull, base and bear")

    monitoring = doc.get("monitoring")
    if not isinstance(monitoring, dict):
        raise ValueError(f"{label}.monitoring must be an object")
    for group in MONITORING_GROUPS:
        rows = _rows(monitoring.get(group), f"{label}.monitoring.{group}")
        for index, item in enumerate(rows):
            field = f"{label}.monitoring.{group}[{index}]"
            _register_id(item, field, all_ids)
            _text(item.get("signal"), f"{field}.signal")
            _text(item.get("whyItMatters"), f"{field}.whyItMatters")
            _validate_citations(item, field, evidence_ids, referenced_evidence)

    unused_evidence = sorted(evidence_ids - referenced_evidence)
    if unused_evidence:
        raise ValueError(f"{label} contains unreferenced evidence IDs: {', '.join(unused_evidence)}")
    unused_sources = sorted(source_ids - referenced_sources)
    if unused_sources:
        raise ValueError(f"{label} contains unreferenced source IDs: {', '.join(unused_sources)}")
    return doc


def load_companies(input_dir: str | Path = DEFAULT_INPUT_DIR) -> list[dict]:
    directory = Path(input_dir)
    paths = sorted(path for path in directory.glob("*.json") if path.is_file())
    if not paths:
        raise ValueError(f"no company deep-dive seed files found in {directory}")
    companies: list[dict] = []
    company_ids: set[str] = set()
    for path in paths:
        try:
            doc = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_reject_constant)
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError(f"unable to read {path}: {exc}") from exc
        validate_company(doc, label=path.name)
        company_id = doc["companyId"]
        if company_id in company_ids:
            raise ValueError(f"duplicate companyId {company_id!r}")
        company_ids.add(company_id)
        companies.append(doc)
    return companies


def audit_held_company_coverage(payload: dict, companies: list[dict]) -> dict:
    """Reconcile validated research dossiers to the current held-company set.

    Funds are excluded from company coverage but remain visible in the audit.
    The current financial-status artifact's explicit omissions are preferred;
    symbol/name rules are a defensive fallback for first-run dashboards.
    """
    stocks = [
        row for row in payload.get("stocks", [])
        if isinstance(row, dict) and row.get("held")
    ]
    omitted = {
        str(row.get("ticker") or "").strip().upper()
        for row in ((payload.get("financialStatus") or {}).get("omitted") or [])
        if isinstance(row, dict)
    }
    fund_symbols: set[str] = set()
    company_symbols: set[str] = set()
    for row in stocks:
        ticker = str(row.get("sym") or "").strip().upper()
        name = str(row.get("name") or "").upper()
        asset = str(row.get("assetClass") or "").upper()
        is_fund = (
            ticker in KNOWN_FUND_SYMBOLS
            or ticker in omitted
            or "ETF" in asset
            or any(hint in name for hint in FUND_NAME_HINTS)
        )
        (fund_symbols if is_fund else company_symbols).add(ticker)

    covered: set[str] = set()
    for company in companies:
        keys = {
            str(company.get("ticker") or "").strip().upper(),
            str(company.get("companyId") or "").strip().upper(),
            *(str(alias).strip().upper() for alias in company.get("aliases") or []),
        }
        covered.update(company_symbols & keys)
    missing = sorted(company_symbols - covered)
    held = sorted(company_symbols)
    return {
        "portfolioAsOf": (payload.get("summary") or {}).get("priceAsOf"),
        "heldSecurityCount": len(stocks),
        "heldCompanySecurityCount": len(held),
        "heldFundSecurityCount": len(fund_symbols),
        "coveredHeldCompanyCount": len(covered),
        "coveragePct": round(len(covered) / len(held) * 100.0, 2) if held else 100.0,
        "heldCompanyTickers": held,
        "coveredHeldCompanyTickers": sorted(covered),
        "missingHeldCompanyTickers": missing,
        "heldFundTickers": sorted(fund_symbols),
    }


def _generated_at(value: str | None) -> str:
    if value is None:
        return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    parsed = _utc_timestamp(value, "generatedAt")
    return parsed.isoformat(timespec="seconds").replace("+00:00", "Z")


def build_artifact(
    input_dir: str | Path = DEFAULT_INPUT_DIR,
    *,
    generated_at: str | None = None,
    coverage_dashboard: str | Path | None = None,
    require_all_held_companies: bool = False,
) -> dict:
    seeds = load_companies(input_dir)
    source_by_id: dict[str, dict] = {}
    source_id_by_url: dict[str, str] = {}
    evidence_ids: set[str] = set()
    companies: list[dict] = []
    for seed in seeds:
        company = copy.deepcopy(seed)
        company.pop("schemaVersion", None)
        sources = company.pop("sources", [])
        for source in sources:
            source_id = source["id"]
            prior = source_by_id.get(source_id)
            if prior is not None and prior != source:
                raise ValueError(f"source ID {source_id!r} has conflicting definitions")
            other_id = source_id_by_url.get(source["url"])
            if other_id is not None and other_id != source_id:
                raise ValueError(
                    f"canonical source URL {source['url']!r} uses both {other_id!r} and {source_id!r}"
                )
            source_by_id[source_id] = copy.deepcopy(source)
            source_id_by_url[source["url"]] = source_id
        for evidence in company["evidence"]:
            if evidence["id"] in evidence_ids:
                raise ValueError(f"duplicate aggregate evidence ID {evidence['id']!r}")
            evidence_ids.add(evidence["id"])
        companies.append(company)

    as_of_dates = [seed["market"]["asOfDate"] for seed in seeds]
    research_times = [
        (seed["researchAsOf"], _utc_timestamp(seed["researchAsOf"], "researchAsOf"))
        for seed in seeds
    ]
    latest_research = max(research_times, key=lambda item: item[1])[0]
    artifact = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": _generated_at(generated_at),
        # Conservative aggregate freshness: the oldest company market date wins.
        "asOfDate": min(as_of_dates),
        "researchAsOf": latest_research,
        "researchOnly": True,
        "decisionGrade": False,
        "summary": {
            "companyCount": len(companies),
            "companyIds": [company["companyId"] for company in companies],
            "evidenceCount": sum(len(company["evidence"]) for company in companies),
            "sourceCount": len(source_by_id),
        },
        "companies": companies,
        "sources": [source_by_id[key] for key in sorted(source_by_id)],
    }
    if coverage_dashboard is not None:
        payload = read_dashboard_payload(coverage_dashboard)
        coverage = audit_held_company_coverage(payload, seeds)
        artifact["summary"]["portfolioCoverage"] = coverage
        if require_all_held_companies and coverage["missingHeldCompanyTickers"]:
            raise ValueError(
                "missing current held-company deep dives: "
                + ", ".join(coverage["missingHeldCompanyTickers"])
            )
    elif require_all_held_companies:
        raise ValueError("--require-all-held-companies requires --dashboard")
    return artifact


def _md(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _metric_text(metric: dict) -> str:
    return f"{_md(metric.get('value'))} {_md(metric.get('unit'))}".strip()


def render_report(artifact: dict) -> str:
    lines = [
        "# Company Deep Dives",
        "",
        f"Generated: {artifact['generatedAt']}",
        f"Curated market data as of: {artifact.get('curatedMarketAsOf', artifact['asOfDate'])}",
        f"Research as of: {artifact['researchAsOf']}",
        "",
        "> Research-only evidence map. It contains no live price, price target, or trade instruction.",
    ]
    coverage = (artifact.get("summary") or {}).get("portfolioCoverage") or {}
    if coverage:
        missing = coverage.get("missingHeldCompanyTickers") or []
        lines.extend([
            "",
            "## Portfolio coverage",
            "",
            f"- Held company securities: {coverage.get('coveredHeldCompanyCount', 0)} / {coverage.get('heldCompanySecurityCount', 0)} covered ({coverage.get('coveragePct', 0)}%).",
            f"- Held fund wrappers: {coverage.get('heldFundSecurityCount', 0)} researched separately on the fund-product scale.",
            f"- Missing company dossiers: {', '.join(missing) if missing else 'none'}.",
        ])
    for company in artifact["companies"]:
        thesis = company["thesis"]
        lines.extend([
            "",
            f"## {_md(company['name'])} ({_md(company['ticker'])})",
            "",
            f"**Thesis status:** `{_md(thesis['status'])}` · **Confidence:** `{_md(thesis['confidence'])}`",
            "",
            _md(company["headline"]),
            "",
            "### KPI snapshot",
            "",
            "| KPI | Period | Value | Comparison |",
            "|---|---|---:|---|",
        ])
        for item in company["kpis"]:
            lines.append(
                f"| {_md(item['label'])} | {_md(item['period'])} | {_metric_text(item)} | {_md(item['comparison'])} |"
            )
        lines.extend([
            "",
            "### Guidance bridge",
            "",
            "| Metric | Prior | Current | Interpretation |",
            "|---|---:|---:|---|",
        ])
        for item in company["guidanceBridge"]:
            lines.append(
                f"| {_md(item['label'])} | {_md(item.get('prior') or '—')} | {_md(item['current'])} | {_md(item['interpretation'])} |"
            )
        lines.extend(["", "### Opportunities and risks", ""])
        for heading, key in (("Opportunity", "opportunities"), ("Risk", "risks")):
            for item in company[key]:
                lines.append(f"- **{heading} — {_md(item['title'])}:** {_md(item['mechanism'])}")
        lines.extend([
            "",
            "### Ecosystem map",
            "",
            "| Layer | Counterparty | Role | Dependency / risk |",
            "|---|---|---|---|",
        ])
        for item in company["relationships"]:
            counterparty = item["counterparty"]
            display = counterparty["name"]
            if counterparty.get("ticker"):
                display += f" ({counterparty['ticker']})"
            lines.append(
                f"| {_md(item['layer'])} | {_md(display)} | {_md(item['role'])} | {_md(item['risk'])} |"
            )
        lines.extend(["", "### Scenarios", ""])
        for item in company["scenarios"]:
            lines.append(f"- **{_md(item['case']).upper()} — {_md(item['title'])}:** {_md(item['implications'])}")
        lines.extend(["", "### Monitoring", ""])
        for group, heading in (
            ("catalysts", "Catalysts"),
            ("invalidationSignals", "Invalidation signals"),
            ("openQuestions", "Open questions"),
        ):
            lines.append(f"**{heading}**")
            lines.append("")
            for item in company["monitoring"][group]:
                lines.append(f"- {_md(item['signal'])} — {_md(item['whyItMatters'])}")
            lines.append("")
    lines.extend(["## Canonical sources", ""])
    for source in artifact["sources"]:
        lines.append(f"- [{_md(source['title'])}]({source['url']}) — {_md(source['publisher'])}")
    reports = artifact.get("portfolioReports") or {}
    if reports:
        lines.extend(["", f"## Held-company report check · {reports['asOf']}", "",
                      "| Ticker | Statement period | Filing date |",
                      "| --- | --- | --- |"])
        for row in reports["companies"]:
            filing = row.get("filing") or {}
            link = f"[{filing['date']}]({filing['url']})" if filing else "Unavailable"
            period = row.get("periodEnd")
            source = f"[{period}]({row['statementUrl']})" if period and row.get("statementUrl") else period or "Unavailable"
            lines.append(f"| {row['ticker']} | {source} | {link} |")
    return "\n".join(lines).rstrip() + "\n"


def write_artifacts(
    artifact: dict,
    out_path: str | Path = DEFAULT_OUT,
    report_path: str | Path = DEFAULT_REPORT,
) -> tuple[Path, Path]:
    out = atomic_write_json(out_path, artifact, indent=2)
    report = atomic_write_text(report_path, render_report(artifact))
    return out, report


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh-reports", action="store_true",
                        help="Retrieve current quarterly statements and filings for held companies.")
    parser.add_argument("--reuse-reports", action="store_true",
                        help="Reuse a prior report check for the same holdings within the snapshot cutoff.")
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT_DIR)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument(
        "--dashboard", type=Path,
        help="Optional current dashboard used to audit held-company research coverage.",
    )
    parser.add_argument(
        "--require-all-held-companies", action="store_true",
        help="Fail closed when any held non-fund security has no validated dossier.",
    )
    parser.add_argument(
        "--generated-at",
        help="Optional deterministic ISO UTC timestamp for tests/reproducible rebuilds.",
    )
    return parser.parse_args(argv)


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv)
    artifact = build_artifact(
        args.input_dir,
        generated_at=args.generated_at,
        coverage_dashboard=args.dashboard,
        require_all_held_companies=args.require_all_held_companies,
    )
    if args.refresh_reports or args.reuse_reports:
        coverage = artifact["summary"].get("portfolioCoverage") or {}
        symbols = coverage.get("heldCompanyTickers")
        if not symbols:
            raise ValueError("held-company reports require a portfolio dashboard with holdings")
        cutoff = dt.date.fromisoformat(coverage["portfolioAsOf"])
        reports = None
        if args.refresh_reports:
            if cutoff != dt.date.today():
                raise ValueError("live report checks require a current portfolio snapshot")
            reports = collect_reports(symbols, cutoff)
        elif args.out.exists():
            previous = json.loads(args.out.read_text()).get("portfolioReports") or {}
            cached = {r["ticker"] for r in previous.get("companies", [])}
            if cached == set(symbols) and previous.get("asOf", "9999") <= cutoff.isoformat():
                reports = previous
        if reports:
            artifact["curatedMarketAsOf"] = artifact["asOfDate"]
            artifact["asOfDate"] = reports["asOf"]
            artifact["portfolioReports"] = reports
    out, report = write_artifacts(artifact, args.out, args.report)
    print(
        f"Wrote {out} and {report}: {artifact['summary']['companyCount']} companies, "
        f"{artifact['summary']['evidenceCount']} evidence records, "
        f"artifact as of {artifact['asOfDate']}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
