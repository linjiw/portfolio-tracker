"""Describe repeat trading decisions using only closes available before each trade."""
import datetime as dt
from collections import defaultdict
from math import isfinite
from statistics import median

from scripts.us_equity_sessions import market_session


# Rank five-session opportunity cost only after repeated adverse trade dates.
WARNING_RULE = {"minDates": 8, "minNonOverlapping": 3, "minMedianCostPp": 0.5}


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
        if previous and (midpoint, len(days)) <= (previous["medianCostPp"], previous["dateCount"]):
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
    return {"through": end, "market20": round(broad, 2), "stock5": round(stock, 2),
            "market5": round(index, 2), "excess5": round(relative, 2), "market": regime, "relative": strength}


def build_decision_replay(stocks, prices, as_of):
    """A unit of observation is one symbol, side and US session across all accounts."""
    market = prices.get("SPY") or {}
    # A missing SPY quote must not silently shorten the measurement window.
    index_closes = prices.get("^GSPC") or {}
    days = sorted(d for d in market.keys() | index_closes.keys()
                  if d <= as_of and (_close(market, d) or _close(index_closes, d)))
    index = {day: i for i, day in enumerate(days)}
    groups = defaultdict(list)
    current = {}
    counts = {"decisions": 0, "classified": 0, "twoSided": 0, "missingContext": 0,
              "matured": 0, "missingExit": 0, "waiting": 0}
    for stock in stocks:
        symbol = stock["sym"]
        if symbol == "SPY":
            continue
        quotes = prices.get(symbol) or {}
        if (stock.get("held") or stock.get("txns")) and days and days[-1] == as_of:
            current[symbol] = _context(quotes, market, days, len(days) - 1)
        days_traded = defaultdict(set)
        for trade in stock.get("txns", []):
            side, date = trade.get("side"), trade.get("date")
            if side in {"BUY", "SELL"} and trade.get("actionType", "TRADE") == "TRADE" and date and date <= as_of:
                days_traded[date].add(side)
        for date, sides in days_traded.items():
            counts["decisions"] += 1
            if len(sides) != 1:
                counts["twoSided"] += 1
                continue
            i = index.get(date)
            context = _context(quotes, market, days, i - 1) if i is not None else None
            if context is None:
                counts["missingContext"] += 1
                continue
            side = next(iter(sides))
            group = (side, context["market"], context["relative"])
            event = {"date": date, "symbol": symbol, "excess": None, "exit": None}
            groups[group].append(event)
            counts["classified"] += 1
            if i + 5 >= len(days):
                counts["waiting"] += 1
                continue
            end = days[i + 5]
            stock_move = _change(quotes, date, end)
            market_move = _change(market, date, end)
            if stock_move is None or market_move is None:
                counts["missingExit"] += 1
                continue
            event.update(exit=end, stock5=round(stock_move, 3), spy5=round(market_move, 3),
                         excess=round(stock_move - market_move, 3))
            counts["matured"] += 1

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
    day = dt.date.fromisoformat(as_of)
    session = market_session(day)
    next_day = day + dt.timedelta(days=1)
    while not (following := market_session(next_day))["open"]:
        next_day += dt.timedelta(days=1)
    return {"warningFrom": session.get("closeAt"), "warningUntil": following["closeAt"],
            "asOf": as_of, "benchmark": "SPY", "benchmarkAsOf": max((d for d in days if _close(market, d)), default=None),
            "counts": counts, "current": current, "patterns": patterns,
            "warningRule": WARNING_RULE.copy(), "worstRepeats": _worst_repeats(groups)}
