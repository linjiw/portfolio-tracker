"""Freeze one pre-trade comparison per warning and validate it on subsequent decisions."""
from collections import defaultdict
from itertools import groupby
from statistics import fmean, median


def _cohorts(rows):
    result = {}
    for label, sign in (("helped", 1), ("hurt", -1)):
        group = [r for r in rows if sign * r["gainPp"] > 0]
        result[label] = {
            "trades": len(group), "dates": len({r["date"] for r in group}),
            "lagged": sum(r["before"]["laggedSPY"] for r in group),
            **{field: median(r["before"][field] for r in group) if group else None
               for field in ("market20", "market5", "stock5", "excess5")},
        }
    return result


def _freeze(completed, min_dates):
    # Include every outcome arriving at the same close before checking the split.
    train = []
    for close, batch in groupby(sorted(completed, key=lambda r: r["exit"]), key=lambda r: r["exit"]):
        train.extend(batch)
        if len({r["date"] for r in train}) < min_dates:
            continue
        cohorts = _cohorts(train)
        helped, hurt = cohorts["helped"], cohorts["hurt"]
        directional = [r for r in train if r["gainPp"] != 0]
        if not helped["trades"] or not hurt["trades"] or len({r["before"]["laggedSPY"] for r in directional}) < 2:
            continue
        # Compare lagging proportions in helped and hurt trades without rounding.
        spread = helped["lagged"] * hurt["trades"] - hurt["lagged"] * helped["trades"]
        return {"close": close, "laggedSPY": spread > 0 if spread else None,
                "cohorts": cohorts, "trades": len(train)}
    return None


def _later_score(rows, min_dates):
    measured = [r for r in rows if r.get("gainPp") is not None]
    gains, vs_spy = defaultdict(list), defaultdict(list)
    for r in measured:
        gains[r["date"]].append(r["gainPp"])
        # On BUY the alternative is SPY itself. On SELL it is retaining the stock.
        vs_spy[r["date"]].append(0.0 if r["side"] == "BUY" else r["excess"])
    def average_and_median(by_day):
        daily = [median(values) for values in by_day.values()]
        return (round(fmean(daily), 6), round(median(daily), 6)) if daily else (None, None)
    gain_mean, gain_median = average_and_median(gains)
    spy_mean, spy_median = average_and_median(vs_spy)
    passed = len(gains) >= min_dates and min(gain_mean, gain_median, spy_mean, spy_median) > 0
    return {"matched": len(rows), "measured": len(measured), "dates": len(gains),
            "helped": sum(r["gainPp"] > 0 for r in measured), "hurt": sum(r["gainPp"] < 0 for r in measured),
            "tied": sum(r["gainPp"] == 0 for r in measured),
            "pending": sum(r["outcome"] == "pending" for r in rows),
            "missing": sum(r["outcome"] == "missing" for r in rows),
            "meanGainPp": gain_mean, "medianGainPp": gain_median,
            "meanVsSpyPp": spy_mean, "medianVsSpyPp": spy_median, "passed": passed}


def apply_later_test(replay, warnings, as_of, cohort_as_of, min_dates):
    """Apply the independent later-results gate after the existing rolling screen."""
    by_setup = defaultdict(list)
    for day in replay["days"]:
        for row in day["trades"]:
            row["screened"] = row["shown"]
            row["shown"] = False
            if row["screened"]:
                by_setup[(row["side"], row["market"], row["relative"])].append(row)

    studies = {}
    for key, rows in sorted(by_setup.items()):
        completed = [r for r in rows if r.get("gainPp") is not None and r.get("before") and r["exit"] <= as_of]
        reference = [r for r in completed if r["exit"] <= cohort_as_of]
        frozen = _freeze(completed, min_dates)
        later, matched, other = [], [], []
        if frozen and frozen["laggedSPY"] is not None:
            later = [r for r in rows if r.get("before") and r["before"]["through"] >= frozen["close"]]
            matched = [r for r in later if r["before"]["laggedSPY"] == frozen["laggedSPY"]]
            other = [r for r in later if r["before"]["laggedSPY"] != frozen["laggedSPY"]]
            # Look up each gate state only after the contributing outcomes close.
            settled = sorted((r for r in matched if r.get("gainPp") is not None), key=lambda r: r["exit"])
            seen = 0
            passed = False
            for day, batch in groupby(matched, key=lambda r: r["date"]):
                trades = list(batch)
                cutoff = trades[0]["before"]["through"]
                count = seen
                while seen < len(settled) and settled[seen]["exit"] <= cutoff:
                    seen += 1
                if seen != count:
                    passed = _later_score(settled[:seen], min_dates)["passed"]
                for r in trades:
                    r["shown"] = passed
                    r["laterMatch"] = True
        studies[key] = {
            "side": key[0], "market": key[1], "relative": key[2],
            "cohorts": _cohorts(reference), "cohortTies": sum(r["gainPp"] == 0 for r in reference),
            "frozen": frozen, "laterTrades": len(later), "later": _later_score(matched, min_dates),
            "otherDirection": _later_score(other, min_dates),
        }

    for w in [*warnings.values(), *replay["triggeredPatterns"]]:
        study = studies.get((w["side"], w["market"], w["relative"]))
        w["laterTest"] = ({"passed": study["later"]["passed"], "laggedSPY": study["frozen"]["laggedSPY"],
                           "result": study["later"]} if study and study["frozen"] else None)
    replay["confirmation"] = {"asOf": as_of, "cohortAsOf": cohort_as_of,
                              "minDates": min_dates, "studies": list(studies.values())}
