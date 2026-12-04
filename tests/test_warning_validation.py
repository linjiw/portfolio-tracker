import datetime as dt

from scripts.warning_validation import apply_later_test


def rows_for(side):
    start = dt.date(2025, 3, 3)
    # First three outcome dates contain both outcome classes and both pre-trade directions.
    samples = [(True, 2), (False, -1), (True, 3), (True, 1), (True, 2), (True, 4),
               (True, -20), (True, 2), (False, 3)]
    days = []
    for i, (lagged, gain) in enumerate(samples):
        day = start + dt.timedelta(weeks=i)
        r = dict(date=day.isoformat(), exit=(day+dt.timedelta(days=4)).isoformat(), side=side, shown=True,
                 market='down', relative='inline', gainPp=gain, excess=gain if side=='SELL' else -gain,
                 outcome='measured', before=dict(through=(day-dt.timedelta(days=3)).isoformat(),
                 laggedSPY=lagged, stock5=1.0, market5=2.0, excess5=-1.0 if lagged else 1.0, market20=-4.0))
        days.append(dict(date=r['date'],trades=[r]))
    return days


def validate(days,side,cohort_close=None):
    replay=dict(days=days,triggeredPatterns=[])
    cutoff=days[-1]['trades'][0]['exit']
    w=dict(side=side,market='down',relative='inline')
    apply_later_test(replay,{side:w},cutoff,cohort_close or cutoff,3)
    return replay['confirmation']['studies'][0], w['laterTest']


def test_freezes_early_condition_and_later_gate_uses_only_prior_completed_dates():
    days=rows_for('SELL')
    original=days[2]['trades'][0]['exit']
    study,live=validate(days,'SELL',original)
    assert study['frozen']['close']==original and study['frozen']['laggedSPY'] is True
    assert study['cohorts']['helped']['trades']==2 and study['cohorts']['hurt']['trades']==1
    assert [d['trades'][0]['shown'] for d in days]==[False,False,False,False,False,False,True,False,False]
    assert not days[-1]['trades'][0].get('laterMatch')
    assert not live['passed'] and not study['later']['passed']
    prefix=rows_for('SELL')[:6]
    early,live=validate(prefix,'SELL',original)
    assert live['passed'] and early['frozen']==study['frozen']
    assert [d['trades'][0]['shown'] for d in prefix]==[d['trades'][0]['shown'] for d in days[:6]]


def test_buying_spy_can_help_relative_to_purchase_but_never_beats_spy():
    days=rows_for('BUY')[:6]
    study,live=validate(days,'BUY')
    assert study['later']['meanGainPp']>0 and study['later']['dates']==3
    assert study['later']['meanVsSpyPp']==study['later']['medianVsSpyPp']==0
    assert not live['passed'] and not any(d['trades'][0]['shown'] for d in days)


def test_same_day_outcomes_are_batched_and_unmatured_labels_stay_out():
    days=rows_for('SELL')[:6]
    third=days[2]['trades'][0]
    # A delayed discovery exit crosses the next trade. That trade cannot enter the test.
    third['exit']=days[3]['date']
    last=days[-1]['trades'][0]
    last.pop('gainPp'); last.update(exit=None,outcome='pending')
    replay=dict(days=days,triggeredPatterns=[])
    apply_later_test(replay,{},days[-1]['date'],days[-1]['date'],3)
    study=replay['confirmation']['studies'][0]
    assert study['frozen']['close']==days[3]['date'] and study['laterTrades']==2
    assert study['later']['measured']==1 and study['later']['pending']==1
    assert not days[3]['trades'][0].get('laterMatch') and not study['later']['passed']


def test_identical_direction_proportions_never_select_a_side_by_tiebreak():
    days=rows_for('SELL')[:3]
    days[2]['trades'].append({**days[2]['trades'][0], 'gainPp':-2})
    days[2]['trades'].append({**days[1]['trades'][0], 'date':days[2]['date'],'exit':days[2]['trades'][0]['exit'],'gainPp':1})
    days[2]['trades'][0]['gainPp']=0
    study,live=validate(days,'SELL')
    assert study['frozen']['laggedSPY'] is None and not live['passed']
