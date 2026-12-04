"""Describe repeat trading decisions using only closes available before each trade."""
import datetime as dt
from collections import defaultdict, deque
from math import isfinite
from statistics import fmean, median

from scripts.us_equity_sessions import ET, market_session
from scripts.warning_validation import apply_later_test


# Rank five-session opportunity cost only after repeated adverse trade dates.
WARNING_RULE = {"minDates": 8, "minNonOverlapping": 3, "minMedianCostPp": 0.5}


MIN_TEST_DATES = 3


def _rank(warning):
    return warning["medianCostPp"], warning["dateCount"]


def _worst_repeats(groups):
    worst = {}
    for (side, regime, relative), events in sorted(groups.items()):
        dates = defaultdict(list)
        for e in events:
            if e["excess"] is not None:
                dates[e["date"]].append(e)
        if len(dates) < WARNING_RULE["minDates"]:
            continue
        days = []
        independent = []
        next_start = ""
        for date, trades in sorted(dates.items()):
            # A buy trails when the stock lags SPY. A sale misses upside when it leads SPY.
            cost = median(t["excess"] for t in trades) * (-1 if side == "BUY" else 1)
            exit_date = trades[0]["exit"]
            days.append({"date": date, "exit": exit_date, "costPp": round(cost, 3),
                         "trades": sorted(trades, key=lambda t: t["symbol"])})
            if date >= next_start:
                independent.append(cost)
                next_start = exit_date
        midpoint = median(day["costPp"] for day in days)
        adverse = sum(day["costPp"] > 0 for day in days)
        if (midpoint < WARNING_RULE["minMedianCostPp"] or 2 * adverse <= len(days)
                or len(independent) < WARNING_RULE["minNonOverlapping"]):
            continue
        # Outcomes first, then date coverage, then the stable alphabetical setup order.
        previous = worst.get(side)
        if previous and (midpoint, len(days)) <= _rank(previous):
            continue
        worst[side] = {"market": regime, "relative": relative, "side": side, "medianCostPp": midpoint,
                       "dateCount": len(days), "adverseDates": adverse, "nonOverlapping": len(independent),
                       "nonOverlappingMedianPp": round(median(independent), 3),
                       "classifiedCount": len(events), "measuredCount": sum(len(rows) for rows in dates.values()),
                       "evidence": list(reversed(days))}
    return worst


def _close(series, day):
    value = series.get(day)
    return value if isinstance(value, (float, int)) and isfinite(value) and value > 0 else None


def _change(series, start, end):
    before, after = _close(series, start), _close(series, end)
    return 100 * (after / before - 1) if before and after else None


def _context(series, market, days, i):
    if i < 20:
        return None
    end = days[i]
    broad = _change(market, days[i - 20], end)
    stock = _change(series, days[i - 5], end)
    index = _change(market, days[i - 5], end)
    if None in (broad, stock, index):
        return None
    relative = stock - index
    regime = "up" if broad >= 2 else "down" if broad <= -2 else "flat"
    strength = "leading" if relative >= 3 else "lagging" if relative <= -3 else "inline"
    return {"through": end, "laggedSPY": relative < 0, "market20": round(broad, 6), "stock5": round(stock, 6),
            "market5": round(index, 6), "excess5": round(relative, 6), "market": regime, "relative": strength}


def _last_close(as_of, observed_at):
    day = dt.date.fromisoformat(as_of)
    instant = dt.datetime.fromisoformat(observed_at).astimezone(ET) if observed_at else None
    if instant:
        day = min(day, instant.date())
    while True:
        session = market_session(day)
        if session["open"] and (not instant or dt.datetime.fromisoformat(session["closeAt"]) <= instant):
            return day.isoformat()
        day -= dt.timedelta(days=1)


def _replay_score(rows, flag="fired"):
    fired = [r for r in rows if r[flag]]
    by_date = defaultdict(list)
    gains = []
    for row in fired:
        if row.get("gainPp") is not None:
            gains.append(row["gainPp"])
            by_date[row["date"]].append(row["gainPp"])
    daily = [median(values) for values in by_date.values()]
    return {"decisions": len(rows), "covered": sum(r.get("market") is not None for r in rows),
            "fired": len(fired), "firedDates": len({r["date"] for r in fired}), "measured": len(gains),
            "helped": sum(v > 0 for v in gains), "hurt": sum(v < 0 for v in gains),
            "tied": sum(v == 0 for v in gains), "pending": sum(r["outcome"] == "pending" for r in fired),
            "missing": sum(r["outcome"] == "missing" for r in fired),
            "measuredDates": len(daily),
            "meanGainPp": round(fmean(daily), 6) if daily else None,
            "medianGainPp": round(median(daily), 6) if daily else None}


def _walk_forward(groups, journal, previous):
    # Each completed label arrives at its exit close. All proposed trades on a date
    # see one frozen ranking, including both sides when intraday ordering is unknown.
    arrivals = [(e["exit"], key, e) for key, events in groups.items() for e in events if e["excess"] is not None]
    arrivals.sort(key=lambda item: item[0])
    available = defaultdict(list)
    qualified = {}
    cursor = 0
    timeline = []
    by_setup = defaultdict(list)
    by_side = {"BUY": [], "SELL": []}
    for day, rows in sorted(journal.items()):
        cutoff = previous.get(day)
        changed = set()
        while cutoff and cursor < len(arrivals) and arrivals[cursor][0] <= cutoff:
            _, key, event = arrivals[cursor]
            available[key].append(event)
            changed.add(key)
            cursor += 1
        for key in changed:
            # Use the live rule, including its gates, weighting and deterministic tie-break.
            qualified[key] = _worst_repeats({key: available[key]}).get(key[0])
        selected = {}
        for key, w in sorted(qualified.items()):
            if not w:
                continue
            side = key[0]
            if side not in selected or _rank(w) > _rank(selected[side]):
                selected[side] = w
        snapshot = {side: {k: w[k] for k in ("market", "relative", "dateCount", "medianCostPp")}
                    for side, w in selected.items()} if cutoff else {}
        rows.sort(key=lambda r: (r["symbol"], r["side"]))
        for r in rows:
            side = r["side"]
            w = snapshot.get(side)
            r["fired"] = bool(w and r.get("market") == w["market"] and r.get("relative") == w["relative"])
            if r["fired"] and r.get("excess") is not None:
                r["gainPp"] = -r["excess"] if side == "BUY" else r["excess"]
            by_side[side].append(r)
            if r.get("market"):
                by_setup[(side, r["market"], r["relative"])].append(r)
        timeline.append({"date": day, "knownThrough": cutoff, "selected": snapshot, "trades": rows})
    scores = {key: _replay_score(rows) for key, rows in by_setup.items()}
    triggered = [dict(side=side, market=regime, relative=strength, replay=stats)
                 for (side, regime, strength), stats in sorted(scores.items()) if stats["fired"]]
    return {"days": timeline, "bySide": {s: _replay_score(rows) for s, rows in by_side.items()},
            "triggeredPatterns": triggered}, scores


def _display_test(completed):
    # Only shadow firings with a known exit reach this function. Hidden candidates
    # keep accumulating evidence, so an initially untested setup can qualify later.
    score = _replay_score(completed)
    dates, mean, midpoint = score["measuredDates"], score["meanGainPp"], score["medianGainPp"]
    status = ("insufficient" if dates < MIN_TEST_DATES else
              "pass" if mean > 0 and midpoint > 0 else "nonpositive")
    return {"status": status, "dates": dates, "trades": score["measured"],
            "meanGainPp": mean, "medianGainPp": midpoint}


def _filter_replay(replay, warnings, close_as_of):
    """Replay the display decision separately from the original candidate selector."""
    rows = [row for day in replay["days"] for row in day["trades"]]
    arrivals = deque(sorted((r for r in rows if r["fired"] and r.get("gainPp") is not None),
                            key=lambda r: r["exit"]))
    closed = defaultdict(list)
    tests = {}
    empty = _display_test([])

    def advance(cutoff):
        changed = set()
        while arrivals and cutoff and arrivals[0]["exit"] <= cutoff:
            r = arrivals.popleft()
            key = (r["side"], r["market"], r["relative"])
            closed[key].append(r)
            changed.add(key)
        for key in changed:
            tests[key] = _display_test(closed[key])

    for day in replay["days"]:
        advance(day["knownThrough"])
        for side, candidate in day["selected"].items():
            key = (side, candidate["market"], candidate["relative"])
            candidate["priorTest"] = tests.get(key, empty)
        for row in day["trades"]:
            row["shown"] = row["fired"] and day["selected"][row["side"]]["priorTest"]["status"] == "pass"

    # The next proposal can use all outcomes already available at the saved close,
    # including ones that matured after the last historical trade.
    advance(close_as_of)
    for w in [*warnings.values(), *replay["triggeredPatterns"]]:
        w["priorTest"] = tests.get((w["side"], w["market"], w["relative"]), empty)
    replay["displayRule"] = {"minCompletedDates": MIN_TEST_DATES}
    _summarize_displayed(replay, warnings, rows)


def _summarize_displayed(replay, warnings, rows):
    by_setup = defaultdict(list)
    for r in rows:
        by_setup[(r["side"], r.get("market"), r.get("relative"))].append(r)
    for w in [*warnings.values(), *replay["triggeredPatterns"]]:
        w["shownReplay"] = _replay_score(by_setup[w["side"], w["market"], w["relative"]], "shown")
    replay["shownTotal"] = _replay_score(rows, "shown")
    replay["shownBySide"] = {side: _replay_score([r for r in rows if r["side"] == side], "shown")
                             for side in replay["bySide"]}


def build_decision_replay(stocks, prices, as_of, *, observed_at=None, cohort_as_of=None):
    """Replay symbol/side decisions across accounts. observed_at timestamps the input price snapshot."""
    market = prices.get("SPY") or {}
    index_closes = prices.get("^GSPC") or {}
    close_as_of = _last_close(as_of, observed_at)
    days = []
    # Use scheduled sessions so a hole in both quote series cannot move an endpoint.
    first = min(market.keys() | index_closes.keys(), default=as_of)
    day = dt.date.fromisoformat(first)
    last = dt.date.fromisoformat(as_of)
    while day <= last:
        if market_session(day)["open"]:
            days.append(day.isoformat())
        day += dt.timedelta(days=1)
    index = {day: i for i, day in enumerate(days)}
    previous = {day: days[i - 1] for i, day in enumerate(days) if i and days[i - 1] <= close_as_of}
    groups, journal = defaultdict(list), defaultdict(list)
    current = {}
    counts = {"decisions": 0, "classified": 0, "twoSided": 0, "missingContext": 0,
              "matured": 0, "missingExit": 0, "waiting": 0}
    for stock in stocks:
        symbol = stock["sym"]
        if symbol == "SPY":
            continue
        quotes = prices.get(symbol) or {}
        if (stock.get("held") or stock.get("txns")) and close_as_of in index:
            current[symbol] = _context(quotes, market, days, index[close_as_of])
        days_traded = defaultdict(set)
        for trade in stock.get("txns", []):
            side, date = trade.get("side"), trade.get("date")
            if side in {"BUY", "SELL"} and trade.get("actionType", "TRADE") == "TRADE" and date and date <= as_of:
                days_traded[date].add(side)
        for date, sides in days_traded.items():
            counts["decisions"] += 1
            mixed = len(sides) > 1
            i = index.get(date)
            context = _context(quotes, market, days, i - 1) if date in previous else None
            event = {"date": date, "symbol": symbol, "excess": None, "exit": None}
            outcome = "pending"
            if i is None:
                outcome = "missing"
            elif i + 5 < len(days) and days[i + 5] <= close_as_of:
                end = days[i + 5]
                stock_move = _change(quotes, date, end)
                market_move = _change(market, date, end)
                outcome = "missing"
                if stock_move is not None and market_move is not None:
                    event.update(exit=end, stock5=round(stock_move, 3), spy5=round(market_move, 3),
                                 excess=round(stock_move - market_move, 3))
                    outcome = "measured"
            for side in sides:
                row = dict(event, side=side, outcome=outcome)
                if context:
                    row.update(market=context["market"], relative=context["relative"], before=context)
                if mixed:
                    row["twoSided"] = True
                journal[date].append(row)
            if mixed:
                counts["twoSided"] += 1
            elif context is None:
                counts["missingContext"] += 1
            else:
                side = next(iter(sides))
                groups[(side, context["market"], context["relative"])].append(event)
                counts["classified"] += 1
                counts[{"pending": "waiting", "missing": "missingExit", "measured": "matured"}[outcome]] += 1

    patterns = []
    for (side, regime, relative), events in groups.items():
        events.sort(key=lambda x: (x["date"], x["symbol"]), reverse=True)
        by_day = defaultdict(list)
        for e in events:
            if e["excess"] is not None:
                by_day[e["date"]].append(e["excess"])
        # Simultaneous orders share a market move. Give every trade date equal weight.
        values = [median(values) for values in by_day.values()]
        patterns.append({"side": side, "market": regime, "relative": relative, "count": len(events),
                         "dates": len({e["date"] for e in events}), "evaluatedDates": len(values),
                         "medianExcess": round(median(values), 2) if len(values) >= 3 else None,
                         "examples": events[:3]})
    patterns.sort(key=lambda p: (-p["dates"], -p["count"], p["side"], p["market"], p["relative"]))
    replay, scores = _walk_forward(groups, journal, previous)
    warnings = _worst_repeats(groups)
    for side, w in warnings.items():
        w["replay"] = scores[side, w["market"], w["relative"]]
    _filter_replay(replay, warnings, close_as_of)
    replay["screenedTotal"] = replay["shownTotal"]
    replay["screenedBySide"] = replay["shownBySide"]
    apply_later_test(replay, warnings, close_as_of, min(cohort_as_of or close_as_of, close_as_of), MIN_TEST_DATES)
    rows = [r for d in replay["days"] for r in d["trades"]]
    _summarize_displayed(replay, warnings, rows)
    for r in rows:
        if not r["screened"]:
            r.pop("before", None)
    day = dt.date.fromisoformat(close_as_of)
    session = market_session(day)
    next_day = day + dt.timedelta(days=1)
    while not (following := market_session(next_day))["open"]:
        next_day += dt.timedelta(days=1)
    return {"warningFrom": session.get("closeAt"), "warningUntil": following["closeAt"],
            "asOf": close_as_of, "inputAsOf": as_of, "benchmark": "SPY",
            "benchmarkAsOf": max((d for d in days if d <= close_as_of and _close(market, d)), default=None),
            "counts": counts, "current": current, "patterns": patterns,
            "warningRule": WARNING_RULE.copy(), "worstRepeats": warnings, "walkForward": replay}
