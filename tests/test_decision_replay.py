import datetime as dt

from scripts.decision_replay import build_decision_replay


def fixture():
    start = dt.date(2025, 1, 1)
    days = [(start + dt.timedelta(days=i)).isoformat() for i in range(60)
            if (start + dt.timedelta(days=i)).weekday() < 5]
    prices = {symbol: {d: 100.0 for d in days} for symbol in ('ABC', 'XYZ', 'SPY', '^GSPC')}
    return days, prices


def stock(symbol, trades):
    return {"sym": symbol, "held": True, "txns": [
        {"date": day, "side": side, "actionType": kind} for day, side, kind in trades]}


def test_context_precedes_trade_and_forward_returns_obey_cutoff():
    days, prices = fixture()
    trade = stock('ABC', [(days[22], 'SELL', 'TRADE')] * 2)
    prices['ABC'][days[22]] = 160  # trading-day move cannot classify the decision
    prices['ABC'][days[27]] = 120
    pending = build_decision_replay([trade], prices, days[26])
    assert pending['counts']['waiting'] == 1 and pending['counts']['decisions'] == 1
    p = build_decision_replay([trade], prices, days[27])['patterns'][0]
    assert (p['market'], p['relative'], p['side']) == ('flat', 'inline', 'SELL')
    assert p['examples'][0]['excess'] == -25 and p['medianExcess'] is None


def test_filters_mechanical_and_two_sided_trades_and_preserves_missing_quotes():
    days, prices = fixture()
    trades = [(days[21], 'BUY', 'TRADE'), (days[21], 'SELL', 'TRADE'),
              (days[22], 'BUY', 'TRADE'), (days[24], 'BUY', 'REINVESTMENT'),
              (days[25], 'BUY', 'OPTION_SETTLEMENT'), (days[0], 'BUY', 'TRADE'),
              (days[24], 'BUY', 'OPEN')]
    del prices['SPY'][days[27]]
    model = build_decision_replay([stock('ABC', trades)], prices, days[27])
    assert model['counts'] == dict(decisions=3, classified=1, twoSided=1,
                                   missingContext=1, matured=0, missingExit=1, waiting=0)
    assert model['current']['ABC'] is None and model['benchmarkAsOf'] == days[26]


def test_weights_trade_dates_equally_and_recomputes_on_new_trades():
    days, prices = fixture()
    a = stock('ABC', [(days[i], 'BUY', 'TRADE') for i in (21, 22, 23)])
    b = stock('XYZ', [(days[21], 'BUY', 'TRADE')])
    for i, value in ((26, 90), (27, 104), (28, 110)):
        prices['ABC'][days[i]] = value
    prices['XYZ'][days[26]] = 150
    p = build_decision_replay([b, a], prices, days[28])['patterns'][0]
    assert p['count'] == 4 and p['evaluatedDates'] == 3
    assert p['medianExcess'] == 10  # daily medians 20, 4, 10
    assert build_decision_replay([a], {}, days[28])['patterns'] == []


def test_warning_ranks_each_action_by_adverse_date_median_and_keeps_counterexamples():
    from scripts.decision_replay import _worst_repeats

    first = dt.date(2026, 3, 2)
    def event(i, excess, symbol='ABC'):
        day = first + dt.timedelta(weeks=i)
        return {'date': day.isoformat(), 'exit': (day + dt.timedelta(days=5)).isoformat(),
                'symbol': symbol, 'stock5': excess, 'spy5': 0, 'excess': excess}

    outcomes = [event(i, x) for i, x in enumerate([-3, -2, -1, -2, -2, 1, 2, 3])]
    # Multiple fills on one date cannot outweigh the other dates.
    outcomes += [event(7, 4, 'XYZ'), {**event(8, 0), 'excess': None, 'exit': None}]
    groups = {('BUY', 'down', 'leading'): outcomes, ('SELL', 'down', 'leading'): outcomes,
              ('BUY', 'flat', 'lagging'): [event(i, -1) for i in range(12)],
              ('SELL', 'up', 'inline'): [event(i, 2) for i in range(8)]}
    winners = _worst_repeats(groups)
    buy, sell = winners['BUY'], winners['SELL']
    assert (buy['market'], buy['relative'], buy['medianCostPp']) == ('down', 'leading', 1.5)
    assert (buy['dateCount'], buy['classifiedCount'], buy['measuredCount'], buy['adverseDates']) == (8, 10, 9, 5)
    assert (buy['nonOverlapping'], buy['nonOverlappingMedianPp']) == (8, 1.5)
    assert buy['evidence'][0]['costPp'] == -3.5
    assert [e['symbol'] for e in buy['evidence'][0]['trades']] == ['ABC', 'XYZ']
    assert (sell['market'], sell['relative'], sell['medianCostPp']) == ('up', 'inline', 2)


def test_warning_rejects_small_samples_overlapping_clusters_and_weak_costs():
    from scripts.decision_replay import _worst_repeats

    def group(excesses, spacing):
        first = dt.date(2026, 1, 5)
        rows = []
        for i, excess in enumerate(excesses):
            day = first + dt.timedelta(days=spacing * i)
            rows.append({'date': day.isoformat(), 'exit': (day + dt.timedelta(days=7)).isoformat(),
                         'symbol': 'ABC', 'excess': excess})
        return {('SELL', 'flat', 'inline'): rows}

    for values, spacing in [([10]*7, 7), ([10]*8, 1), ([4]*4+[0]*4, 7), ([.499]*8, 7)]:
        assert _worst_repeats(group(values, spacing)) == {}
    assert _worst_repeats(group([.5]*8, 7))['SELL']['medianCostPp'] == .5


def test_closed_holding_can_be_reviewed_for_reentry_and_warning_expires_at_next_close():
    from scripts.us_equity_sessions import market_session

    start, cutoff = dt.date(2026, 10, 1), '2026-11-25'
    days = [(start + dt.timedelta(days=i)) for i in range(56)]
    prices = {sym: {d.isoformat(): 100 for d in days if market_session(d)['open']} for sym in ('ABC', 'SPY')}
    former = {**stock('ABC', [('2026-10-27', 'SELL', 'TRADE')]), 'held': False}
    model = build_decision_replay([former], prices, cutoff)
    assert model['current']['ABC']['through'] == cutoff
    assert model['warningFrom'] == '2026-11-25T16:00-05:00'
    assert model['warningUntil'] == '2026-11-27T13:00-05:00'
