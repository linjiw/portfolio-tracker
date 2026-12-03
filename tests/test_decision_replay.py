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
