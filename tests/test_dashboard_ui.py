"""Focused regression tests for the self-contained dashboard UI shell."""

from __future__ import annotations

import re

import generate


def test_render_html_makes_executable_data_script_safe() -> None:
    hostile = "</script><script>alert('broker text')</script>&\u2028\u2029"
    html = generate.render_html({"hostile": hostile})

    # The template owns the only real closing script tag. Payload text cannot
    # terminate it, start markup, or retain JS line-separator code points.
    assert html.count("</script>") == 1
    assert hostile not in html
    assert "\\u003c/script\\u003e\\u003cscript\\u003e" in html
    assert "\\u0026" in html
    assert "\\u2028\\u2029" in html
    assert "__DATA__" not in html


def test_hostile_broker_and_artifact_text_stays_data_not_markup() -> None:
    payload = {
        "stocks": [{"sym": "BAD", "name": '<img src=x onerror="alert(1)">'}],
        "artifactHealth": {
            "artifacts": {
                "research": {
                    "status": "provisional",
                    "reason": "</script><svg onload=alert(2)>",
                    "decisionGrade": False,
                }
            }
        },
        "sources": [{"url": "javascript:alert(3)", "name": "bad source"}],
    }
    html = generate.render_html(payload)

    assert "<img src=x" not in html
    assert "<svg onload" not in html
    assert html.count("</script>") == 1


def test_dashboard_uses_one_alert_ledger_and_artifact_health_fallback() -> None:
    src = generate.HTML_TEMPLATE

    assert "function buildAlertModel()" in src
    assert "const AM=buildAlertModel()" in src
    assert "const ALERTS=buildAlertModel()" in src
    assert "function artifactHealthEntries()" in src
    assert "DATA.artifactHealth" in src
    assert "marginShortPutContracts" in src
    assert "account:margin-unknown" in src
    assert "research:aics-history" in src
    assert "'provisional'" in src
    assert "x.decisionGrade===false" in src
    assert "research:aics-decision-grade" in src
    assert "x.stale===true||x.decisionGrade===false" not in src
    assert "const researchArtifacts=" in src
    assert "个数据产物受限/待复核" in src


def test_dashboard_preserves_routes_and_escapes_search_echo() -> None:
    src = generate.HTML_TEMPLATE

    assert "function aicsJump(id)" in src
    assert 'href="#aics-' not in src
    assert "「${esc(q)}」" in src
    assert "「${q}」" not in src
    assert "role=\"listbox\"" not in src


def test_primary_external_text_and_urls_are_hardened() -> None:
    src = generate.HTML_TEMPLATE

    assert "const safeUrl=value=>" in src
    assert "u.protocol==='https:'||u.protocol==='http:'" in src
    assert 'href="${s.url}"' not in src
    assert "const u=safeUrl(s.url)" in src
    assert "rel=\"noopener noreferrer\"" in src
    assert '<h2 class="t">${esc(s.sym)}</h2><span class="nm">${esc(s.name)}</span>' in src
    assert 'data-aics-preset="${esc(s.id)}"' in src
    assert "aicsScenarioApplyPreset('${s.id}')" not in src


def test_dynamic_rows_do_not_interpolate_symbols_into_javascript() -> None:
    src = generate.HTML_TEMPLATE

    assert "onclick=\"stockGo('${" not in src
    assert "onclick=\"MMSEL='${" not in src
    assert 'onclick="stockGo(this.dataset.sym)' in src
    assert 'onclick="marketMassSelect(this.dataset.mmSym)' in src
    assert "if(!mmSymbols().includes(sym))return" in src


def test_local_storage_rendering_is_allowlisted_and_escaped() -> None:
    src = generate.HTML_TEMPLATE

    assert "['cap','equal','invvol'].includes(s.policy)" in src
    assert "['edge','center'].includes(s.glide)" in src
    assert "const jesc=s=>esc(s||'')" in src
    assert 'value="${esc(v==null?\'\':String(v))}"' in src


def test_decision_and_market_research_copy_is_html_escaped() -> None:
    src = generate.HTML_TEMPLATE

    assert "${esc(dp.headline||st.label)}" in src
    assert "${esc(c.verdict||'')}" in src
    assert "${mmEsc((item.role||[]).join(' · '))}" in src
    assert "${esc(D.asOf||'—')}" in src


def test_memory_flow_route_has_a_real_panel_not_only_a_nav_button() -> None:
    src = generate.HTML_TEMPLATE

    assert "memflow:()=>memoryEvidenceCard()+memoryLeverageCard()+memoryFlowCard()" in src
    assert "导出逐日数据 CSV" in src
    assert "function memoryLeverageCard()" in src
    assert "function memoryLeverageChart(D)" in src
    assert "DATA.memoryLeverage" in src
    assert "高分表示可观察到的杠杆更拥挤" in src
    assert "它不是下跌概率、崩盘概率或自动交易信号" in src
    assert "data-seg=\"memflow\"" in src
    assert "P.sharesIssuedDenominatorVerified" in src
    assert "mfNum(P.adsPerLocalShare,0)" in src
    assert "10 ADS = 1 common" not in src


def test_mobile_views_do_not_silently_truncate_evidence() -> None:
    src = generate.HTML_TEMPLATE

    assert "researchRows.slice(0,14).map" not in src
    assert "return rows.slice(0,14).map" not in src
    assert "const mobile=rows.slice(0,16).map" not in src
    assert ".recent-actions" in src
    assert "class=\"stock-jump\"" in src
    assert ".seg[data-seg=\"tx\"] table th:nth-child" not in src


def test_account_copy_and_composition_do_not_overstate_cash() -> None:
    src = generate.HTML_TEMPLATE

    assert "已知正现金" in src
    assert "资产（正额分项）" in src
    assert "负债 / 净负额（单独展示）" in src
    assert "保证金借记 (margin debit) 与购买力不在本导出中" in src
    assert "历史验证不足" in src
    assert "hist0.statisticalMetricsAvailable===true" in src
    assert "hist0.minimumEvaluatedPairs" in src


def test_ndx_credit_spread_scorecard_is_realized_only_and_precedes_reference_risk() -> None:
    src = generate.HTML_TEMPLATE

    assert "function ndxCreditSpreadBarChart(rows)" in src
    assert "function ndxCreditSpreadPerformanceCard()" in src
    assert "DATA.ndxCreditSpreads" in src
    assert "r.pnlKind==='REALIZED'" in src
    assert "NDX call credit spread 与 put credit spread 每笔已实现盈亏柱状图" in src
    assert "组持有中 · 不计入战绩" in src
    assert "同一开仓日与到期日的 Call/Put 两翼可能属于一组 iron condor" in src
    assert re.search(
        r"bridgeCard\(\)\+\s*ndxCreditSpreadPerformanceCard\(\)\+\s*"
        r"`<div class=\"ref-divider\"[^`]*以下为参考资料 · 点开查看",
        src,
    )


def test_return_and_realized_quality_are_visible_and_alertable() -> None:
    src = generate.HTML_TEMPLATE

    assert "S.twrQuality" in src
    assert "S.mwrQuality" in src
    assert "S.realizedPnlQuality" in src
    assert "quality:twr" in src
    assert "quality:mwr" in src
    assert "quality:realized" in src
    assert "s.realizedConfidence" in src
    assert "s.realizedBasisScope" in src
    assert "s.realizedWarnings" in src


def test_partial_risk_slice_and_mobile_controls_are_explicit() -> None:
    src = generate.HTML_TEMPLATE

    assert "风险贡献覆盖 ${cq.coverageWeightPct??0}%" in src
    assert "覆盖切片资金" in src
    assert "低于 ${cq.minimumCoverageWeightPct??80}% 会整块停用" in src
    assert '[role="button"].note-lk' in src
    assert "min-width:var(--tap-min);min-height:var(--tap-min)" in src
    assert ".ctx{right:8px; left:auto; transform:none; max-width:70vw; font-size:var(--t-sm); padding:9px 14px; cursor:pointer; min-height:var(--tap-min)}" in src
    assert "#qbar::after" in src


def test_ai_watch_entry_proxies_are_not_mislabeled_as_valuation_or_earnings() -> None:
    src = generate.HTML_TEMPLATE

    assert "d.pricePositionBand||'—'" in src
    assert "d.priceVolatilityRisk||'—'" in src
    assert "Price vs trailing median" in src
    assert "Price-volatility proxy" in src
    assert "d.valuationBand||'—'" not in src
    assert "d.postEarningsGapRisk||'—'" not in src


def test_market_freshness_uses_local_dates_and_standard_exchange_holidays() -> None:
    src = generate.HTML_TEMPLATE

    # Date-only strings must not be parsed as UTC and shifted to the prior day
    # in US time zones. Standard exchange holidays are not trading sessions.
    assert "new Date(Number(m[1]),Number(m[2])-1,Number(m[3]),12)" in src
    assert "function usMarketHolidays(y)" in src
    assert "!usMarketHolidays(d.getFullYear()).has(dateKey(d))" in src


def test_close_vs_intraday_ui_respects_producer_quality_gate() -> None:
    src = generate.HTML_TEMPLATE

    assert "m.dataQualityStatus==='PASS'" in src
    assert "DATA INSUFFICIENT" in src
    assert "allPortfolioWindowsPass" in src
    assert "ok:qualityOk(w)" in src


def test_company_deep_dive_loader_uses_registered_artifact_key(monkeypatch) -> None:
    seen = {}

    def fake_loader(out_dir, key, reference_date=None, health=None):
        seen.update(
            out_dir=out_dir,
            key=key,
            reference_date=reference_date,
            health=health,
        )
        return {"companies": []}

    monkeypatch.setattr(generate, "_load_optional_artifact", fake_loader)
    health = {}

    assert generate.load_company_deep_dives("/tmp/research", "2026-07-14", health) == {
        "companies": []
    }
    assert seen == {
        "out_dir": "/tmp/research",
        "key": "companyDeepDives",
        "reference_date": "2026-07-14",
        "health": health,
    }


def test_company_deep_dive_is_a_real_research_workspace_route() -> None:
    src = generate.HTML_TEMPLATE

    assert "deepdive:'公司深研'" in src
    assert re.search(r"label:'研究·AI'[^\n]*'deepdive'", src)
    assert 'data-seg="deepdive"' in src
    assert "deepdive:()=>companyDeepDiveTab()" in src
    assert "deepdive:['companyDeepDives']" in src
    assert "memflow:['memoryFlow','memoryLeverage']" in src
    assert "payload[\"companyDeepDives\"] = load_company_deep_dives" in open(
        generate.__file__, encoding="utf-8"
    ).read()


def test_memory_leverage_payload_is_loaded_into_dashboard() -> None:
    source = open(generate.__file__, encoding="utf-8").read()

    assert 'return _load_optional_artifact(out_dir, "memoryLeverage"' in source
    assert 'payload["memoryLeverage"] = load_memory_leverage' in source


def test_company_deep_dive_has_complete_decision_surface() -> None:
    src = generate.HTML_TEMPLATE

    for fn in (
        "function companyDeepDiveTab()",
        "function ddLiveOverlay(c)",
        "function ddSnapshotComparison(c)",
        "function ddGuidance(c)",
        "function ddEcosystem(c)",
        "function ddOpportunityRisk(c)",
        "function ddScenarios(c)",
        "function ddMonitoring(c)",
        "function ddEvidenceLedger(c)",
    ):
        assert fn in src

    assert "Q1 / Q2 财务对照" in src
    assert "H1 → H2 required → Q3 → Q4 → FY" in src
    assert "Base case：" in src
    assert "上游 · Upstream" in src
    assert "下游 · Customers" in src
    assert "互补与扩张 · Complements" in src
    assert "替代与对冲 · Substitutes" in src
    assert "BULL / BASE / BEAR" in src
    assert "证据账本" in src


def test_company_deep_dive_dynamic_content_and_source_links_are_hardened() -> None:
    src = generate.HTML_TEMPLATE

    assert "function deepDiveMatch(id)" in src
    assert "function deepDiveSelect(id)" in src
    assert "const c=deepDiveMatch(id);if(!c)return" in src
    assert 'value="${esc(x.companyId)}"' in src
    assert '${esc(c.headline||T.summary||\'—\')}' in src
    assert '${esc(e.claim||\'\')}' in src
    assert "const s=sm.get(id),u=s&&safeUrl(s.url)" in src
    assert 'href="${u}" target="_blank" rel="noopener noreferrer"' in src
    assert 'href="${s.url}"' not in src
    assert 'data-deepdive-id="${esc(deepDive.companyId)}"' in src
    assert "deepDiveOpen(this.dataset.deepdiveId)" in src


def test_company_deep_dive_uses_live_overlays_without_invented_targets() -> None:
    src = generate.HTML_TEMPLATE

    assert "const keys=[c.ticker,...(c.aliases||[])]" in src
    assert "(DATA.summary||{}).marketValue" in src
    assert "(A.portfolioOverlay||{}).totalAicsWeightPct" in src
    assert "DATA.financialStatus||{}" in src
    assert "priceToEarningsTTM" in src
    assert "freeCashFlowYieldTTM" in src
    assert "非目标价；用条件和信号管理论点" in src
    assert "Math.random" not in src


def test_portfolio_valuation_is_a_real_all_holdings_workspace_route() -> None:
    src = generate.HTML_TEMPLATE
    source = open(generate.__file__, encoding="utf-8").read()

    assert "valuation:'估值区间'" in src
    assert re.search(r"label:'研究·AI'[^\n]*'valuation'", src)
    assert 'data-seg="valuation"' in src
    assert "valuation:()=>portfolioValuationCard()" in src
    assert "valuation:['portfolioValuation']" in src
    assert 'return _load_optional_artifact(out_dir, "portfolioValuation"' in source
    assert 'payload["portfolioValuation"] = load_portfolio_valuation' in source


def test_portfolio_valuation_surface_is_explicit_and_fail_closed() -> None:
    src = generate.HTML_TEMPLATE

    for fn in (
        "function portfolioValuationCard()",
        "function portfolioValuationDetail(r)",
        "function valScenarioBlock(r)",
        "function valOfficialBlock(r)",
        "function valFinancialBlock(r)",
        "function valTechnicalBlock(r)",
        "function valFutureDirectionBlock(r)",
    ):
        assert fn in src
    assert "研究草案（research-only / non-decision-grade）· 12–18 个月" in src
    assert "Yahoo 第三方分析师 low / median / high 一致预期" in src
    assert "它们<b>不等于内部公允价值</b>" in src
    assert "fallback 行不会显示目标价" in src
    assert "草案买入带" in src
    assert "草案减仓带" in src
    assert "Base upside" in src
    assert "fallback 方法明确不显示 Bear / Base / Bull 目标价" in src
    assert "fallback 的 “—” 是有意留空，不是零美元目标价" in src
    assert "const mobile=rows.map" in src
    assert "data-val-ticker" in src
    assert "valuationSelect(this.dataset.valTicker)" in src
    assert "onclick=\"valuationSelect('${" not in src


def test_portfolio_valuation_detail_keeps_thesis_and_target_sources_separate() -> None:
    src = generate.HTML_TEMPLATE

    assert "const t=c.thesis||{}" in src
    assert "['未来方向',t.summary||c.headline]" in src
    assert "['主要机会',t.keyOpportunity]" in src
    assert "['失效风险',t.keyRisk]" in src
    assert "进入公司深研 →" in src
    assert 'data-deepdive-id="${esc(c.companyId)}"' in src
    assert "deepDiveOpen(this.dataset.deepdiveId)" in src
    assert "它们<b>没有参与</b> Yahoo low / median / high 目标价" in src
    assert "issuer-reported facts · 不是分析师预测" in src
    assert "标准化筛查是背景证据，不是目标价模型" in src
    assert "技术背景不替代基本面公允价值" in src

def test_every_workspace_tool_has_a_description_and_renderer() -> None:
    src = generate.HTML_TEMPLATE
    registry = src.split("const WS_MAP=[", 1)[1].split("];", 1)[0]
    routes = re.findall(r"'([a-z]+)'", ",".join(re.findall(r"segs:\[([^\]]+)\]", registry)))
    template = src.split('<template id="portfolio-tabs">', 1)[1].split("</template>", 1)[0]
    buttons = re.findall(r'<button data-seg="([^"]+)" title="[^"]+">', template)
    renderers = src.split("const PANEL_RENDERERS_OV={", 1)[1].split("\n};", 1)[0]
    assert len(routes) == len(set(routes))
    assert sorted(routes) == sorted(buttons)
    assert set(routes) == set(re.findall(r"^ ([a-z]+):", renderers, flags=re.M))
    assert "ov:WS_MAP.flatMap(w=>w.segs)" in src
    assert "const segs=VALID_SEG.ov" in src
