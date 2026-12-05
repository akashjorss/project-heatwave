"""Tools the orchestrator uses to review and correct the Timestral demand forecast.

Timestral is a general forecasting model and does not know the French calendar, so it forecasts a
normal working day on public holidays and bridge days. These tools let the orchestrator see the
calendar, look up how demand behaved on such days in the past, and apply a correction that the
evidence supports. All numbers come from code; the orchestrator only chooses whether and how much.
"""
import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

import national as NAT
import situation as SIT

HERE = Path(__file__).resolve().parent
PARIS = "Europe/Paris"
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


# ------------------------------------------------------------------ calendar
def easter(year):
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def french_holidays(year):
    e = easter(year)
    return {date(year, 1, 1): "New Year's Day", e + timedelta(days=1): "Easter Monday", date(year, 5, 1): "Labour Day",
            date(year, 5, 8): "Victory Day 1945", e + timedelta(days=39): "Ascension Thursday",
            e + timedelta(days=50): "Whit Monday", date(year, 7, 14): "Bastille Day (14 July)",
            date(year, 8, 15): "Assumption (15 August)", date(year, 11, 1): "All Saints' Day",
            date(year, 11, 11): "Armistice Day", date(year, 12, 25): "Christmas Day"}


def holiday_name(d):
    return french_holidays(d.year).get(d)


def day_type(d):
    if holiday_name(d):
        return "public_holiday"
    if d.weekday() >= 5:
        return "weekend"
    if (d.weekday() == 0 and holiday_name(d + timedelta(days=1))) or (d.weekday() == 4 and holiday_name(d - timedelta(days=1))):
        return "bridge_day"
    return "working_day"


def get_calendar(start_date, days):
    """Calendar of the forecast horizon: weekday, weekend, French public holidays and bridge days."""
    d0 = date.fromisoformat(str(start_date)[:10])
    out = []
    for i in range(int(max(1, min(10, days)))):
        d = d0 + timedelta(days=i)
        t = day_type(d)
        out.append({"date": d.isoformat(), "weekday": WEEKDAYS[d.weekday()], "day_type": t, "public_holiday": holiday_name(d),
                    "note": {"public_holiday": "public holiday: demand is usually well below a normal working day",
                             "bridge_day": "bridge day between a public holiday and a weekend: many people are off",
                             "weekend": "weekend", "working_day": "normal working day"}[t]})
    return {"days": out, "special_days": [x["date"] for x in out if x["day_type"] in ("public_holiday", "bridge_day")]}


# ------------------------------------------------------------------ evidence from past days of the same type
def _daily():
    s = SIT.SERIES["load"].dropna().tz_convert(PARIS)
    g = s.groupby(s.index.date)
    df = pd.DataFrame({"peak": g.max(), "mean": g.mean(), "n": g.count()})
    return df[df.n >= 23]


DAILY = _daily()


def _ratio(d):
    """Demand on day d relative to the same weekday one week before and after (normal working days only)."""
    refs = [x for x in (d - timedelta(days=7), d + timedelta(days=7)) if x in DAILY.index and day_type(x) == "working_day"]
    if d not in DAILY.index or not refs:
        return None
    ref = DAILY.loc[refs].mean()
    return round(float(DAILY.loc[d, "peak"] / ref["peak"]), 3), round(float(DAILY.loc[d, "mean"] / ref["mean"]), 3)


def get_day_type_effect(target_date, asof):
    """How national demand behaved on past days of the same type as target_date, measured before as_of."""
    d = date.fromisoformat(str(target_date)[:10])
    t = day_type(d)
    if t in ("working_day", "weekend"):
        return {"date": d.isoformat(), "day_type": t, "evidence": [], "supports_correction": False,
                "note": "No calendar effect to correct: Timestral sees weekly patterns in its history."}
    last = (asof - pd.Timedelta(days=8)).date()  # both reference weeks must already be observed
    rows = []
    for x in DAILY.index:
        if x >= date(2022, 1, 10) and x <= last and x.weekday() < 5 and day_type(x) == t:
            r_ = _ratio(x)
            if r_:
                rows.append({"date": x.isoformat(), "weekday": WEEKDAYS[x.weekday()], "occasion": holiday_name(x) or "bridge day",
                             "peak_ratio": r_[0], "daily_mean_ratio": r_[1], "_gap": abs((x.timetuple().tm_yday - d.timetuple().tm_yday))})
    rows = sorted(rows, key=lambda z: z["_gap"])[:8]  # the closest in the year: same season matters for demand
    for z in rows:
        z.pop("_gap")
    if not rows:
        return {"date": d.isoformat(), "day_type": t, "evidence": [], "supports_correction": False, "note": "No comparable past day found."}
    ratios = [z["daily_mean_ratio"] for z in rows] + [z["peak_ratio"] for z in rows]
    means = sorted(z["daily_mean_ratio"] for z in rows)
    return {"date": d.isoformat(), "day_type": t, "public_holiday": holiday_name(d), "supports_correction": True,
            "evidence": rows,
            "daily_mean_ratio_median": means[len(means) // 2], "ratio_min": min(ratios), "ratio_max": max(ratios),
            "how_computed": ("ratio = national load on that day divided by the average of the same weekday one week before and one "
                             "week after (normal working days only); Energy-Charts load; only days fully observed before as_of; "
                             "the 8 comparable days closest in the calendar year"),
            "how_to_use": "a correction factor inside [ratio_min, ratio_max] is supported; the median daily mean ratio is the central estimate"}


# ------------------------------------------------------------------ correction of the forecast
MIN_HOURS = 12  # a day ratio is applied only when at least half of that local day is in the horizon


class Review:
    """State of one forecast review: the cycle's demand forecast, the evidence gathered, the corrections applied."""

    def __init__(self, cycle, asof):
        self.c, self.asof = cycle, asof
        self.evidence, self.applied = {}, []
        self.before = {k: list(cycle["national_demand_mw"][k]) for k in ("q10", "q50", "q90")}
        dem = cycle["national_demand_mw"]
        self.local_dates = [(SIT.START + pd.Timedelta(hours=t)).tz_convert(PARIS).date().isoformat() for t in dem["t_idx"]]

    def horizon_days(self):
        dem = self.c["national_demand_mw"]
        out = {}
        for i, d in enumerate(self.local_dates):
            o = out.setdefault(d, {"date": d, "hours_in_horizon": 0, "peak_q50_mw": 0, "peak_q90_mw": 0, "_sum": 0.0})
            o["hours_in_horizon"] += 1
            o["peak_q50_mw"] = max(o["peak_q50_mw"], dem["q50"][i])
            o["peak_q90_mw"] = max(o["peak_q90_mw"], dem["q90"][i])
            o["_sum"] += dem["q50"][i]
        res = []
        for o in out.values():
            res.append({"date": o["date"], "weekday": WEEKDAYS[date.fromisoformat(o["date"]).weekday()], "hours_in_horizon": o["hours_in_horizon"],
                        "peak_q50_mw": SIT.r(o["peak_q50_mw"]), "peak_q90_mw": SIT.r(o["peak_q90_mw"]),
                        "mean_q50_mw": SIT.r(o["_sum"] / o["hours_in_horizon"])})
        return res

    def tool(self, name, args):
        if name == "get_calendar":
            return get_calendar(args.get("start_date") or self.local_dates[0], int(args.get("days", 3)))
        if name == "get_day_type_effect":
            ev = get_day_type_effect(args["date"], self.asof)
            self.evidence[ev["date"]] = ev
            return ev
        if name == "apply_demand_correction":
            return self.apply(str(args["date"])[:10], float(args["factor"]), str(args.get("reason", "")))
        raise ValueError(f"unknown tool {name}")

    def apply(self, d, factor, reason):
        ev = self.evidence.get(d)
        if d not in self.local_dates:
            return {"applied": False, "error": f"{d} is not in the forecast horizon ({self.local_dates[0]} to {self.local_dates[-1]})"}
        if not ev or not ev.get("supports_correction"):
            return {"applied": False, "error": "call get_day_type_effect for this date first; a correction needs evidence from past days"}
        lo, hi = ev["ratio_min"] - 0.02, ev["ratio_max"] + 0.02
        if not (lo <= factor <= hi):
            return {"applied": False, "error": f"factor {factor} is outside the range the evidence supports ({ev['ratio_min']} to {ev['ratio_max']})"}
        if any(a["date"] == d for a in self.applied):
            return {"applied": False, "error": f"{d} is already corrected"}
        dem = self.c["national_demand_mw"]
        idx = [i for i, x in enumerate(self.local_dates) if x == d]
        if len(idx) < MIN_HOURS:
            return {"applied": False, "error": (f"only {len(idx)} hours of {d} are in the forecast horizon; the day ratio is measured on whole "
                                                f"days and does not hold for a few night hours. Leave this day as it is; a later cycle will see it in full.")}
        b50, b90 = max(dem["q50"][i] for i in idx), max(dem["q90"][i] for i in idx)
        tens_before = SIT.tension(self.asof, self.c)[0]
        for k in ("q10", "q50", "q90"):
            for i in idx:
                dem[k][i] = dem[k][i] * factor
        tens_after = SIT.tension(self.asof, self.c)[0]
        rec = {"applied": True, "date": d, "factor": factor, "reason": reason, "hours_corrected": len(idx),
               "day_peak_q50_mw_before": SIT.r(b50), "day_peak_q50_mw_after": SIT.r(b50 * factor),
               "day_peak_q90_mw_before": SIT.r(b90), "day_peak_q90_mw_after": SIT.r(b90 * factor),
               "horizon_peak_q90_mw_before": tens_before["peak_demand_q90_mw"], "horizon_peak_q90_mw_after": tens_after["peak_demand_q90_mw"],
               "tension_before": tens_before["level"], "tension_after": tens_after["level"]}
        self.applied.append(rec)
        return rec

    def hindsight(self):
        """After the fact: error of the median forecast against actual load, before and after the review."""
        dem = self.c["national_demand_mw"]
        act = SIT.SERIES["load"]
        out = {}
        dates = sorted({a["date"] for a in self.applied}) or []
        for d in dates:
            idx = [i for i, x in enumerate(self.local_dates) if x == d]
            pairs = [(self.before["q50"][i], dem["q50"][i], act.get(SIT.START + pd.Timedelta(hours=dem["t_idx"][i]))) for i in idx]
            pairs = [p for p in pairs if p[2] is not None and not pd.isna(p[2])]
            if pairs:
                mb = sum(abs(p[0] - p[2]) for p in pairs) / len(pairs)
                ma = sum(abs(p[1] - p[2]) for p in pairs) / len(pairs)
                out[d] = {"hours": len(pairs), "mae_before_mw": SIT.r(mb), "mae_after_mw": SIT.r(ma),
                          "actual_peak_mw": SIT.r(max(p[2] for p in pairs)),
                          "forecast_peak_before_mw": SIT.r(max(p[0] for p in pairs)), "forecast_peak_after_mw": SIT.r(max(p[1] for p in pairs))}
        return out


REVIEW_TOOLS = [
    {"type": "function", "function": {
        "name": "get_calendar",
        "description": "French calendar for the forecast horizon: weekday, weekends, public holidays and bridge days.",
        "parameters": {"type": "object", "properties": {
            "start_date": {"type": "string", "description": "First day, YYYY-MM-DD (local Paris date)."},
            "days": {"type": "integer", "description": "Number of days, 1 to 10."}}, "required": ["start_date", "days"]}}},
    {"type": "function", "function": {
        "name": "get_day_type_effect",
        "description": ("How national demand behaved on past public holidays or bridge days compared with normal working days: a table of "
                        "past days with their demand ratio, and the range a correction factor may take."),
        "parameters": {"type": "object", "properties": {
            "date": {"type": "string", "description": "The special day in the horizon, YYYY-MM-DD."}}, "required": ["date"]}}},
    {"type": "function", "function": {
        "name": "apply_demand_correction",
        "description": ("Multiply the Timestral demand forecast (q10, q50, q90) of one local day by a factor supported by get_day_type_effect. "
                        "Returns the peaks before and after and the tension level before and after."),
        "parameters": {"type": "object", "properties": {
            "date": {"type": "string", "description": "Day to correct, YYYY-MM-DD."},
            "factor": {"type": "number", "description": "Multiplier, for example 0.9 for 10 percent lower."},
            "reason": {"type": "string", "description": "One short sentence."}}, "required": ["date", "factor", "reason"]}}},
]

REVIEW_TASK = (
    "You are the national orchestrator. Before any decision, review the Timestral demand forecast in INPUT and criticise it. Timestral is "
    "a general forecasting model: it does not know the French calendar, so on public holidays and bridge days it tends to forecast a "
    "normal working day, which is too high. Step 1: call get_calendar for the days of the horizon. Step 2: for every public holiday or "
    "bridge day, call get_day_type_effect to see how demand behaved on such days in the past. Step 3: if the evidence supports it, call "
    "apply_demand_correction for that day with a factor inside the supported range (use the median daily mean ratio unless you have a "
    "reason not to). Correct a day only if at least 12 of its hours are in the horizon (see hours_in_horizon): the ratio is measured on whole days and does not hold for a few night hours. If the calendar shows no special day, correct nothing. Then write `forecast_review` (2 to 3 sentences: what is "
    "wrong with the forecast and why, or that nothing is wrong), `corrections` (list of objects with date, factor and reason, exactly "
    "the corrections you applied; empty list if none) and `confidence` (low, medium or high, with the evidence count in mind).")


# ------------------------------------------------------------------ one cycle from the Timestral forecast pack
def cycle_from_pack(day, as_of_hour=6):
    """Build the flow's cycle for `day` (YYYY-MM-DD) from forecasts/forecast_steps_saint_laurent.json.

    Forecasts were issued at 00:00 UTC of that day; the decision is taken at as_of_hour UTC, so only later hours are used.
    """
    pack = json.load(open(HERE.parent / "forecasts" / "forecast_steps_saint_laurent.json"))
    cyc = next((x for x in pack["cycles"] if x["as_of_utc"].startswith(day)), None)
    if cyc is None:
        raise SystemExit(f"no forecast issued on {day} in the pack")
    asof = pd.Timestamp(f"{day}T{as_of_hour:02d}:00:00Z")
    steps = [s for s in cyc["forecast_steps"] if pd.Timestamp(s["timestamp"]) > asof]
    tids = [int((pd.Timestamp(s["timestamp"]) - SIT.START) / pd.Timedelta(hours=1)) for s in steps]
    hours = [pd.Timestamp(s["timestamp"]) for s in steps]
    sl_units = SIT.CFG["plants"]["saint_laurent"]["units"]
    av, _ = NAT.hourly_avail(asof, sl_units, hours)
    avail = [sum(av[u][i] for u in sl_units) for i in range(len(hours))]

    def q(prefix):
        return {"t_idx": tids, "q10": [s[f"{prefix}_q10"] for s in steps], "q50": [s[f"{prefix}_q50"] for s in steps],
                "q90": [s[f"{prefix}_q90"] for s in steps]}

    return {"as_of_utc": asof.strftime("%Y-%m-%dT%H:%M:%SZ"), "t_idx": int((asof - SIT.START) / pd.Timedelta(hours=1)),
            "issued_utc": cyc["as_of_utc"], "national_demand_mw": q("demand"),
            "saint_laurent": {"river_temp_c": q("temp"), "river_flow_m3s": q("flow"), "heating_c": {"t_idx": tids, "available_mw": avail}},
            "day_ahead_price_eur_mwh": dict(q("price"), published=[bool(s.get("price_is_published")) for s in steps]),
            "_source": "forecasts/forecast_steps_saint_laurent.json (Timestral-209M, issued " + cyc["as_of_utc"] + ")",
            "_demand_actual": "load", "_review": True}
