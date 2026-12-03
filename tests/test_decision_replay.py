import datetime as dt

from scripts.decision_replay import build_decision_replay
from scripts.us_equity_sessions import market_session


def fixture():
    start = dt.date(2025, 1, 1)
    days = [(start + dt.timedelta(days=i)).isoformat() for i in range(60)
            if market_session(start + dt.timedelta(days=i))["open"]]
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


def test_walk_forward_waits_for_exit_close_freezes_same_day_and_reselects():
    from scripts.decision_replay import _walk_forward

    start = dt.date(2025, 3, 3)
    def dates(i):
        day = start + dt.timedelta(weeks=i)
        return day.isoformat(), (day + dt.timedelta(days=4)).isoformat()
    def sample(i, value, symbol='A'):
        day, end = dates(i)
        return dict(date=day, exit=end, symbol=symbol, excess=value)
    # The eighth outcome becomes known after the close on Friday. A Friday order
    # cannot use it. The following Monday's buys and sells share the same snapshot.
    buy = ('BUY', 'up', 'leading')
    sell = ('SELL', 'up', 'leading')
    alt = ('BUY', 'flat', 'lagging')
    groups = {buy: [sample(i, -2) for i in range(8)], sell: [sample(i, 3) for i in range(8)],
              alt: [sample(i+1, -4) for i in range(8)]}
    fri, mon, later = dates(7)[1], dates(8)[0], dates(9)[0]
    def row(day, sym, side, outcome, value):
        return dict(date=day, symbol=sym, side=side, market='up', relative='leading', outcome=outcome, excess=value)
    journal = {fri: [row(fri, 'A', 'BUY', 'measured', -2)],
               mon: [row(mon, 'B', 'BUY', 'pending', None), row(mon, 'A', 'BUY', 'measured', -5),
                     row(mon, 'C', 'SELL', 'measured', -5), row(mon, 'D', 'SELL', 'missing', None)],
               later: [row(later, 'A', 'BUY', 'measured', -12)]}
    previous = {day: (dt.date.fromisoformat(day)-dt.timedelta(days=3 if day!=fri else 1)).isoformat()
                for day in journal}
    replay, scores = _walk_forward(groups, journal, previous)
    first, second, third = replay['days']
    assert first['selected'] == {} and not first['trades'][0]['fired']
    assert second['selected']['BUY']['dateCount'] == 8
    assert [r['symbol'] for r in second['trades']] == ['A','B','C','D']
    assert all(r['fired'] for r in second['trades'])
    assert third['selected']['BUY']['market'] == 'flat' and not third['trades'][0]['fired']
    assert scores[buy]['helped'] == scores[buy]['pending'] == 1 and scores[buy]['medianGainPp'] == 5
    assert scores[sell]['hurt'] == scores[sell]['missing'] == 1 and scores[sell]['medianGainPp'] == -5


def test_replay_prefix_is_invariant_to_future_prices_and_checks_both_observed_sides():
    start = dt.date(2026, 2, 2)
    days = [(start + dt.timedelta(days=i)).isoformat() for i in range(145)
            if market_session(start + dt.timedelta(days=i))['open']]
    prices = {s: {day: 100.0 for day in days} for s in ('SPY', 'ABC')}
    entries = list(range(21, 79, 7))
    # Use a unique stock per training observation to retain identical pre-trade setups.
    stocks = []
    for j,i in enumerate(entries):
        sym = 'T'+str(j)
        prices[sym] = dict(prices['SPY'])
        prices[sym][days[i+5]] = 98
        stocks.append(stock(sym, [(days[i], 'BUY', 'TRADE')]))
    mixed = stock('ABC', [(days[85], 'BUY', 'TRADE'), (days[85], 'SELL', 'TRADE')])
    stocks.append(mixed)
    prices['ABC'][days[90]]=130
    end=build_decision_replay(stocks, prices, days[93])
    prefix=build_decision_replay(list(reversed(stocks)), prices, days[85])
    def decisions(model):
        return [(d['knownThrough'],d['selected'],[(r['symbol'],r['side'],r['fired'],r['shown']) for r in d['trades']])
                for d in model['walkForward']['days']]
    assert decisions(prefix)==decisions(end)
    buy,sell=end['walkForward']['days'][-1]['trades']
    assert buy['twoSided'] and buy['fired'] and buy['gainPp']==-30 and not sell['fired']
    assert prefix['walkForward']['days'][-1]['trades'][0]['outcome']=='pending'
    assert end['counts']['twoSided']==1 and end['worstRepeats']['BUY']['measuredCount']==len(entries)


def test_unfinished_close_and_missing_benchmark_sessions_never_shift_outcomes():
    days,prices=fixture()
    trade=stock('ABC',[(days[25],'BUY','TRADE')])
    # Both reference quotes are missing on an intermediate open session.
    for sym in ('SPY','^GSPC'):
        del prices[sym][days[27]]
    prices['ABC'][days[30]]=120
    prices['ABC'][days[31]]=160
    intraday=build_decision_replay([trade],prices,days[30],observed_at=days[30]+'T13:00:00-05:00')
    assert intraday['asOf']==days[29] and intraday['counts']['waiting']==1
    assert intraday['current']['ABC']['through']==days[29]
    final=build_decision_replay([trade],prices,days[31])
    r=final['walkForward']['days'][0]['trades'][0]
    assert r['exit']==days[30] and r['excess']==20


def test_display_test_requires_three_completed_dates_and_both_measures_positive():
    from scripts.decision_replay import _display_test

    def snapshot(daily):
        rows = [dict(date=str(i), fired=True, outcome='measured', gainPp=gain)
                for i, gains in enumerate(daily) for gain in gains]
        return _display_test(rows)

    assert snapshot([])['status'] == 'insufficient'
    assert snapshot([[2] * 12, [3]])['status'] == 'insufficient'
    assert snapshot([[-15], [1], [2]])['status'] == 'nonpositive'
    assert snapshot([[15], [-1], [-2]])['status'] == 'nonpositive'
    assert snapshot([[-3], [1], [2]])['status'] == 'nonpositive'
    stats = snapshot([[3] * 10, [1], [-2]])
    assert stats == dict(status='pass', dates=3, trades=12, meanGainPp=.666667, medianGainPp=1)


def test_filtered_replay_uses_prior_shadow_firings_and_separates_displayed_results():
    from scripts.decision_replay import _filter_replay

    first = dt.date(2026, 3, 2)
    def make_day(i, proposals):
        date = first + dt.timedelta(weeks=i)
        trades = []
        for side, gain, exit_offset in proposals:
            trades.append(dict(date=date.isoformat(), side=side, market='down', relative='inline', fired=True,
                               gainPp=gain, outcome='measured' if gain is not None else 'pending',
                               exit=(date+dt.timedelta(days=exit_offset)).isoformat() if gain is not None else None))
        return dict(date=date.isoformat(), knownThrough=(date-dt.timedelta(days=3)).isoformat(), trades=trades,
                    selected={s: dict(market='down', relative='inline') for s in ('BUY', 'SELL')})

    # The third positive exit is on day 3 itself. Its close first becomes usable on day 4.
    days = [make_day(i,[('BUY',2,4)]) for i in range(2)]
    days += [make_day(2,[('BUY',2,7)]), make_day(3,[('BUY',None,0)]),
             make_day(4,[('BUY',-20,4),('BUY',-10,4),('SELL',2,4)]),
             make_day(5,[('BUY',2,4)])]
    warnings = {s:dict(side=s, market='down', relative='inline') for s in ('BUY','SELL')}
    replay = dict(days=days,bySide={'BUY':{},'SELL':{}},triggeredPatterns=[])
    _filter_replay(replay,warnings,(first+dt.timedelta(weeks=6)).isoformat())

    assert [sum(r['shown'] for r in d['trades']) for d in days] == [0,0,0,0,2,0]
    assert days[3]['selected']['BUY']['priorTest']['dates'] == 2
    assert days[4]['selected']['BUY']['priorTest']['dates'] == 3
    assert days[5]['selected']['BUY']['priorTest']['status'] == 'nonpositive'
    assert warnings['BUY']['priorTest']['dates'] == 5  # includes last hidden trade after it matures
    assert warnings['SELL']['priorTest']['status'] == 'insufficient'
    score = replay['shownTotal']
    assert (score['fired'],score['hurt'],score['measuredDates'],score['meanGainPp']) == (2,2,1,-15)
    assert warnings['BUY']['shownReplay'] == replay['shownBySide']['BUY']
