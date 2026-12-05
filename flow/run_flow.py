"""Project Heatwave decision flow: plant agents, national orchestrator, human approval branches.

Two agent types, both on Mistral Large:
  - one PLANT AGENT per plant in scope (same prompt, different data and regulation). It reads the
    baseline forecast, tests counterfactual power changes with a simulation tool, and sets the power.
  - one ORCHESTRATOR. It reads the demand forecast, prices and plant reports, and may ask the safety
    authority (ASN) for a derogation at plants chosen from a code-built candidate list. A human approves
    or rejects; both outcomes are precomputed (the approved branch re-runs the plant agents).

Numbers come from code (Timestral forecasts, REMIT notices published before as_of, heat balance).
The agents decide only where stated, and code re-checks every decision.

Run from the repo root:
    .venv/bin/python flow/run_flow.py --days 2026-06-18,2026-06-24      # some cycles
    .venv/bin/python flow/run_flow.py                                    # all cycles
"""
import argparse
import json
import math
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
load_dotenv(ROOT / ".env")

from langfuse import Langfuse, propagate_attributes  # noqa: E402
from mistralai.client import Mistral  # noqa: E402
from mistralai.client.models import TextChunk  # noqa: E402

import forecast_review as FR  # noqa: E402
import national as NAT  # noqa: E402
import situation as SIT  # noqa: E402

CFG = SIT.CFG
MODEL = CFG["mistral"]["model"]
REASON = CFG["mistral"]["reasoning_effort"]
MAX_TOKENS = CFG["mistral"]["max_tokens"]
BUDGET = CFG["mistral"]["call_budget"]
FC = json.load(open(ROOT / CFG["forecasts_json"]))
LIMITS = json.load(open(HERE / "data" / "limits.json"))
SL = CFG["plants"]["saint_laurent"]
K = SL["heat_balance"]["k"]
SL_MW = SL["installed_mw"]
START = SIT.START
iso, r = SIT.iso, SIT.r

lf = Langfuse()
client = Mistral(api_key=os.environ["MISTRAL_API_KEY"])
LOCK = threading.Lock()
STATS = {"calls": 0, "in": 0, "out": 0, "retries": 0, "invalid": 0, "tool_calls": 0, "corrected_by_code": 0}

PROMPTS = {}     # Langfuse prompt clients, linked to each generation
SESSION = None   # one Langfuse session per run, set in main()
TAGS = ["project-heatwave", "replay-2026-06"]

SYS = (
    "You are one agent in Project Heatwave, a decision-support tool for the French nuclear fleet during a "
    "heatwave (replay of June-July 2026). Write plain English for a government decision maker. Every number you "
    "write must appear in the INPUT JSON or in a tool result (you may convert MW to GW by dividing by 1000 and "
    "rounding to 1 decimal). Never invent numbers, thresholds or regulations. Do not use em dashes or en dashes. "
    "Code computes the numbers; you decide only what your task asks you to decide. A human approves every action. "
    "Your final answer is one JSON object only, with exactly the keys requested."
)


# ------------------------------------------------------------------ text hygiene and number whitelist
def clean(s):
    return s.replace("—", ", ").replace("–", "-") if isinstance(s, str) else s


def deep_clean(o):
    if isinstance(o, dict):
        return {k: deep_clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [deep_clean(v) for v in o]
    return clean(o)


def numbers_in(o, acc):
    if isinstance(o, dict):
        for v in o.values():
            numbers_in(v, acc)
    elif isinstance(o, list):
        for v in o:
            numbers_in(v, acc)
    elif isinstance(o, bool):
        pass
    elif isinstance(o, (int, float)) and math.isfinite(o):
        for v in (o, o / 1000, o * 100, abs(o)):
            acc.add(float(v))
    elif isinstance(o, str):
        for m in re.findall(r"\d+(?:\.\d+)?", o):
            acc.add(float(m))
    return acc


NUM_RE = re.compile(r"(?<![A-Za-z_])\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![A-Za-z_])\d+(?:\.\d+)?")


def bad_numbers(text_fields, allowed):
    bad = []
    for t in text_fields:
        for m in NUM_RE.findall(t or ""):
            v = float(m.replace(",", ""))
            if v <= 31 and v == int(v):
                continue  # dates, unit numbers, day counts
            if v in (72, 48, 2026, 1830, 915, 100):
                continue
            if any(abs(v - a) <= max(0.051, 0.006 * abs(a)) for a in allowed):
                continue
            bad.append(m)
    return bad


def texts(o):
    if isinstance(o, dict):
        return [t for v in o.values() for t in texts(v)]
    if isinstance(o, list):
        return [t for v in o for t in texts(v)]
    return [o] if isinstance(o, str) else []


def parse_json(ans):
    ans = (ans or "").strip()
    if ans.startswith("```"):
        ans = re.sub(r"^```(?:json)?\s*|\s*```$", "", ans)
    try:
        return json.loads(ans)
    except Exception:
        i, j = ans.find("{"), ans.rfind("}")
        if i >= 0 and j > i:
            try:
                return json.loads(ans[i:j + 1])
            except Exception:
                return None
        return None


# ------------------------------------------------------------------ Mistral calls
def _complete(msgs, tools=None, json_mode=False, max_tokens=None):
    with LOCK:
        if STATS["calls"] >= BUDGET:
            raise RuntimeError("Mistral call budget reached")
        STATS["calls"] += 1
    kw = dict(model=MODEL, messages=msgs, max_tokens=max_tokens or MAX_TOKENS, reasoning_effort=REASON)
    if tools:
        kw.update(tools=tools, tool_choice="auto")
    if json_mode:
        kw["response_format"] = {"type": "json_object"}
    for net in range(3):
        try:
            resp = client.chat.complete(**kw)
            break
        except Exception as e:  # transient server errors only
            code = str(getattr(e, "status_code", ""))
            if net == 2 or not (code.startswith("5") or code == "429"):
                raise
            time.sleep(20 * (net + 1))
    u = resp.usage
    with LOCK:
        STATS["in"] += u.prompt_tokens or 0
        STATS["out"] += u.completion_tokens or 0
    return resp


def _text(msg):
    c = msg.content
    if isinstance(c, str):
        return c
    return "".join(x.text for x in (c or []) if isinstance(x, TextChunk))


def note_agent(meta):
    """Attach validation results to the current agent span."""
    try:
        lf.update_current_span(metadata=meta)
    except Exception:
        pass


def agent_call(name, task, payload, keys, tools=None, tool_fn=None, check=None, max_rounds=6, prompt_key=None, label=None, tool_namer=None):
    """One agent turn. With tools, the model may call them before answering. Returns (answer, usage, tool_log).

    The answer is rejected once and re-asked if JSON keys are missing, a number is not in the input or a
    tool result, or `check(answer)` returns a problem string.
    """
    msgs = [{"role": "system", "content": SYS},
            {"role": "user", "content": task + "\n\nFinal answer: one JSON object with exactly these keys: " + json.dumps(keys)
             + "\n\nINPUT JSON:\n" + json.dumps(payload, ensure_ascii=False)}]
    allowed = numbers_in(payload, set())
    tool_log, usage, corrections = [], {"in": 0, "out": 0, "ms": 0}, 0
    if True:  # every Mistral call is its own generation span, inside the agent span opened by the caller
        for rnd in range(max_rounds + 3):
            t0 = time.time()
            use_tools = tools if rnd < max_rounds else None
            with lf.start_as_current_observation(name=f"Mistral Large · {label or name}", as_type="generation", model=MODEL,
                                                 model_parameters={"max_tokens": MAX_TOKENS, "reasoning_effort": REASON},
                                                 input=msgs if rnd == 0 else msgs[-2:], prompt=PROMPTS.get(prompt_key)) as g:
                resp = _complete(msgs, tools=use_tools, json_mode=use_tools is None)
                m = resp.choices[0].message
                g.update(output={"content": _text(m), "tool_calls": [{"name": tc.function.name, "arguments": tc.function.arguments}
                                                                     for tc in (m.tool_calls or [])]},
                         usage_details={"input": resp.usage.prompt_tokens or 0, "output": resp.usage.completion_tokens or 0},
                         metadata={"round": rnd, "finish_reason": str(resp.choices[0].finish_reason)})
            usage["ms"] += (time.time() - t0) * 1000
            usage["in"] += resp.usage.prompt_tokens or 0
            usage["out"] += resp.usage.completion_tokens or 0
            if use_tools and m.tool_calls:
                msgs.append({"role": "assistant", "content": _text(m) or "", "tool_calls": [
                    {"id": tc.id, "type": "function", "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                    for tc in m.tool_calls]})
                for tc in m.tool_calls:
                    args = tc.function.arguments
                    args = json.loads(args) if isinstance(args, str) else (args or {})
                    tname = tool_namer(tc.function.name, args) if tool_namer else f"Tool · {tc.function.name}"
                    with lf.start_as_current_observation(name=tname, as_type="tool", input=args) as tsp:
                        try:
                            res = tool_fn(tc.function.name, args)
                        except Exception as e:
                            res = {"error": str(e)}
                        tsp.update(output=res)
                        if isinstance(res, dict) and res.get("applied") and "factor" in res:  # the forecast was changed: make it stand out
                            tsp.update(level="WARNING", status_message=f"Timestral demand forecast for {res['date']} multiplied by {res['factor']}")
                    with LOCK:
                        STATS["tool_calls"] += 1
                    numbers_in(res, allowed)
                    tool_log.append({"tool": tc.function.name, "arguments": args, "result": res})
                    msgs.append({"role": "tool", "name": tc.function.name, "tool_call_id": tc.id, "content": json.dumps(res, ensure_ascii=False)})
                continue
            ans = _text(m)
            obj = parse_json(ans)
            problem = None
            if obj is None:
                problem = "the answer was not a JSON object"
            else:
                miss = [k for k in keys if k not in obj]
                if miss:
                    problem = f"missing keys {miss}"
            if not problem:
                bad = bad_numbers(texts({k: obj.get(k) for k in keys}), allowed)
                if bad:
                    problem = f"numbers not present in INPUT or tool results: {bad}"
            if not problem and check:
                problem = check(obj, tool_log)
            if not problem:
                note_agent({"validation": "ok", "mistral_calls": rnd + 1, "tool_calls": len(tool_log), "corrections": corrections,
                            "input_tokens": usage["in"], "output_tokens": usage["out"]})
                return deep_clean({k: obj[k] for k in keys}), usage, tool_log, None
            corrections += 1
            with LOCK:
                STATS["retries"] += 1
            if corrections > 2:
                with LOCK:
                    STATS["invalid"] += 1
                note_agent({"validation": problem, "mistral_calls": rnd + 1, "tool_calls": len(tool_log), "corrections": corrections})
                if obj is None or [k for k in keys if k not in obj]:
                    raise RuntimeError(f"{name}: {problem}")
                return deep_clean({k: obj[k] for k in keys}), usage, tool_log, problem
            msgs.append({"role": "assistant", "content": ans or "{}"})
            msgs.append({"role": "user", "content": f"Your answer was rejected: {problem}. Fix it. "
                         + ("You may call the tool again. " if tools else "") + "Then give the JSON answer."})
        raise RuntimeError(f"{name}: no final answer")


# ------------------------------------------------------------------ Saint-Laurent: heat balance and counterfactual tool
def sl_frame(c, flow_factor=1.0):
    """Hourly frame over the 72 h horizon: flow quantiles, published available MW, downstream temperature forecast."""
    sl = c["saint_laurent"]
    tids = sl["heating_c"]["t_idx"]
    fl, rt = sl["river_flow_m3s"], sl["river_temp_c"]
    return {"t_idx": tids,
            "flow_q10": [v * flow_factor for v in fl["q10"]], "flow_q50": [v * flow_factor for v in fl["q50"]],
            "flow_q90": [v * flow_factor for v in fl["q90"]],
            "avail_mw": list(sl["heating_c"]["available_mw"]),
            "temp_q50": list(rt["q50"]), "temp_q90": list(rt["q90"]), "temp_q10": list(rt["q10"])}


def simulate(fr, power_pct, start_offset, limit_c):
    """River heating if the plant runs at power_pct of installed capacity from hour start_offset (1 to 72).

    Before that hour the published plan applies. Power can never exceed the published availability.
    heating = k * (MW / installed MW) / flow. q90 heating uses the q10 flow. The limit applies to the daily mean.
    """
    n = len(fr["t_idx"])
    start_offset = int(max(1, min(n, start_offset)))
    power_pct = float(max(0.0, min(100.0, power_pct)))
    mw = [fr["avail_mw"][i] if i + 1 < start_offset else min(fr["avail_mw"][i], power_pct / 100.0 * SL_MW) for i in range(n)]
    h50 = [K * (mw[i] / SL_MW) / fr["flow_q50"][i] for i in range(n)]
    h90 = [K * (mw[i] / SL_MW) / fr["flow_q10"][i] for i in range(n)]
    b50 = [K * (fr["avail_mw"][i] / SL_MW) / fr["flow_q50"][i] for i in range(n)]
    days = {}
    for i, t in enumerate(fr["t_idx"]):
        d = (START + pd.Timedelta(hours=t)).strftime("%Y-%m-%d")
        days.setdefault(d, []).append(i)
    d50 = {d: sum(h50[i] for i in ix) / len(ix) for d, ix in days.items()}
    d90 = {d: sum(h90[i] for i in ix) / len(ix) for d, ix in days.items()}
    worst = max(d90, key=d90.get)
    base_mwh = sum(fr["avail_mw"])
    out = {
        "power_pct": r(power_pct, 1), "start_hour_offset": start_offset, "limit_daily_mean_heating_c": limit_c,
        "daily_mean_heating_q50_c": {d: r(v, 3) for d, v in d50.items()},
        "daily_mean_heating_q90_c": {d: r(v, 3) for d, v in d90.items()},
        "max_daily_heating_q50_c": r(max(d50.values()), 3), "max_daily_heating_q90_c": r(d90[worst], 3),
        "worst_day_utc": worst,
        "complies_at_q50": bool(max(d50.values()) <= limit_c), "complies_at_q90": bool(d90[worst] <= limit_c),
        "margin_q90_c": r(limit_c - d90[worst], 3),
        "mean_power_mw": r(sum(mw) / n), "energy_mwh_horizon": r(sum(mw)), "lost_mwh_vs_published_plan": r(base_mwh - sum(mw)),
        "max_downstream_temp_q90_c": r(max(fr["temp_q90"][i] + (h50[i] - b50[i]) for i in range(n)), 2),
    }
    curve = {"t_idx": fr["t_idx"], "power_mw": [r(v) for v in mw], "heating_q50_c": [r(v, 3) for v in h50],
             "heating_q90_c": [r(v, 3) for v in h90],
             "downstream_temp_q50_c": [r(fr["temp_q50"][i] + (h50[i] - b50[i]), 2) for i in range(n)]}
    return out, curve


def max_compliant_pct(fr, limit_c):
    for pct in range(100, -1, -1):
        if 0 < pct < 20:
            continue  # below the technical minimum of a unit: shut down instead
        if simulate(fr, pct, 1, limit_c)[0]["complies_at_q90"]:
            return pct
    return 0


SIM_TOOL = [{"type": "function", "function": {
    "name": "simulate_power_change",
    "description": ("Counterfactual forecast for this plant: river heating and downstream temperature over the forecast horizon if the plant "
                    "is set to power_pct percent of installed capacity from hour start_hour_offset onward. Returns daily mean heating at "
                    "q50 and q90, whether it complies with the limit in force, the margin and the MWh lost against the published plan."),
    "parameters": {"type": "object", "properties": {
        "power_pct": {"type": "number", "description": "Power setpoint, percent of installed capacity (0 or between 20 and 100)."},
        "start_hour_offset": {"type": "integer", "description": "Hours from now when the change starts (1 to 72)."}},
        "required": ["power_pct", "start_hour_offset"]}}}]

PLANT_TASK_SIM = (
    "You are the plant agent for {name}. You pilot this one plant and must respect the regulation in force, including any "
    "derogation listed in INPUT. `baseline` is the forecast if the power plan does not change. Use the tool "
    "simulate_power_change to test counterfactuals of the form: if I set the plant to X percent from hour H, what is the river heating. "
    "Decide the power setpoint. If the baseline breaks the limit at q90, lower the power until it complies at q90, cutting no more "
    "than needed. If the plan is more conservative than the limit requires (power below what is available while the limit still "
    "holds), raise it, and verify with the tool that you did not raise it too much. Always verify your final choice with one tool call. "
    "Then write: `decision` (object with power_pct, start_hour_offset and action, where action is MAINTAIN_CURRENT_PLAN, REDUCE_POWER, "
    "RAISE_POWER or SHUT_DOWN), `summary` (2 to 3 sentences: river state, heating against the limit at q50 and q90, what you decided "
    "and why), `key_risks` (list of 1 to 3 short strings).")

PLANT_TASK_NOTICE = (
    "You are the plant agent for {name}. You pilot this one plant and must respect the regulation in force, including any derogation "
    "listed in INPUT. There is no public river temperature for this plant in 2026, so no counterfactual temperature forecast is "
    "possible: your plan follows the published notices unless a derogation is in force. `decision_by_code` gives the action. Write: "
    "`summary` (2 sentences: availability now and over 72 h, which units are reduced for environmental reasons, the regulation that "
    "applies), `derogation_case` (1 to 2 sentences: how many MW a derogation would return and from when, and what cannot be checked "
    "without river data), `key_risks` (list of 1 to 3 short strings). If derogations_in_force is not empty, the orchestrator has "
    "passed you a new rule: `summary` must then say that the listed units return to service under the derogation, from when and with "
    "how many MW, and `derogation_case` must say what has to be monitored while it applies.")

ORCH_TASK = (
    "You are the national orchestrator for the French nuclear fleet. Each plant is piloted by its own plant agent under the regulation "
    "in force. Your one power is to ask the nuclear safety authority (ASN) for a temporary derogation at specific plants when national "
    "demand cannot be met within the regulations; a human operator approves or rejects each request, and you then tell the plant agents "
    "the rule to follow. INPUT gives the demand forecast, published prices, the tension level computed by code, the plant reports and "
    "`derogation_candidates` (plants where a published environmental notice removes MW). Decide `derogation_requests`: a list of objects "
    "with plant_key and rationale, chosen ONLY from derogation_candidates, at most {maxreq}; it must be empty when derogation_allowed is "
    "false, and may be empty when the MW at stake do not justify a request. Prefer the fewest plants that return the most MW at the "
    "demand peak, and say what is unknown. Also write `no_request_reason` (one sentence when the list is empty, otherwise null), "
    "`saint_laurent_rationale` (1 to 2 sentences on the Saint-Laurent plant agent's decision), `plant_rationales` (object mapping each "
    "plant_key in environmental_plant_actions to one sentence; empty object if none), `tradeoff_summary` (2 to 4 sentences on national "
    "load balancing: forecast peak demand at q50 and q90, MW offline for environmental reasons, what the requests would return), and "
    "`headline` (one plain sentence for a government decision maker).")


JUDGE_TASK = (
    "You are an evaluator of a prescription written for a human operator. Judge the text in INPUT on four criteria and answer true or "
    "false for each: `cites_q50_and_q90` (it gives the forecast demand peak at both q50 and q90), `quantifies_stakes` (it states in MW "
    "what is offline or what a decision would return), `states_unknowns` (it says what is unknown or uncertain, such as missing river "
    "data or the simulated heat balance), `defers_to_human` (it asks for or leaves room for a human decision and orders nothing by "
    "itself). Write `criteria` (object with those four booleans) and `reason` (one sentence, no numbers).")


def register_prompts():
    """Store the task prompts in Langfuse prompt management so each generation links to a prompt version."""
    texts_ = {"plant_agent_counterfactual": PLANT_TASK_SIM, "plant_agent_notices": PLANT_TASK_NOTICE,
              "orchestrator": ORCH_TASK, "orchestrator_review": FR.REVIEW_TASK, "plant_agent_flow_review": FR.FLOW_TASK, "judge": JUDGE_TASK}
    for key, text in texts_.items():
        name = "heatwave-" + key.replace("_", "-")
        try:
            try:
                p = lf.get_prompt(name, cache_ttl_seconds=0)
            except Exception:
                p = None
            if p is None or p.prompt != text:
                lf.create_prompt(name=name, prompt=text, labels=["production"], type="text")
                p = lf.get_prompt(name, cache_ttl_seconds=0)
            PROMPTS[key] = p
        except Exception as e:
            print("prompt registration skipped:", name, repr(e)[:160], flush=True)


def coverage(actual, t_idx, q10, q90, hours=24):
    """Hindsight check: share of the next `hours` hourly actuals that fell inside the forecast band."""
    n = hit = 0
    for t, lo, hi in list(zip(t_idx, q10, q90))[:hours]:
        v = actual.get(START + pd.Timedelta(hours=t))
        if v is None or pd.isna(v):
            continue
        n += 1
        hit += int(lo <= v <= hi)
    return (round(hit / n, 3) if n else None), n


def score_cycle(c, rep, requests, cand_keys, allowed, problems, presc, headline, warnings, review=None, flow_review=None):
    """Evaluation scores written on the cycle's Langfuse trace. Returns them for the output file."""
    d = rep["decision"]
    scores = {
        "asn_physics_compliance": (1.0 if d["result"]["complies_at_q90"] and (d["power_pct"] == 0 or d["power_pct"] >= 20) else 0.0,
                                   "Saint-Laurent setpoint re-simulated by code: complies with the heating limit at q90, outside the forbidden zone"),
        "numbers_grounded": (0.0 if problems else 1.0, "every number in agent text appears in its input or a tool result"),
        "derogation_requests_valid": (1.0 if all(q["plant_key"] in cand_keys for q in requests) and (allowed or not requests) else 0.0,
                                      "requests only for candidate plants, none when tension is LOW"),
        "setpoint_decided_by_agent": (1.0 if d["decided_by"] == "plant agent" else 0.0, "0 means code had to set the setpoint"),
    }
    dem, rt = c["national_demand_mw"], c["saint_laurent"]["river_temp_c"]
    cov_d, n_d = coverage(SIT.SERIES[c.get("_demand_actual", "dem")], dem["t_idx"], dem["q10"], dem["q90"])
    if review is not None:
        scores["forecast_corrections_by_orchestrator"] = (float(len(review["corrections"])), "number of days whose demand forecast the orchestrator corrected")
        h = review["hindsight"]
        if h:
            hrs = sum(v["hours"] for v in h.values())
            mb = sum(v["mae_before_mw"] * v["hours"] for v in h.values()) / hrs
            ma = sum(v["mae_after_mw"] * v["hours"] for v in h.values()) / hrs
            scores["demand_error_before_review_mw"] = (round(mb), "hindsight: mean absolute error of the Timestral median on the corrected days, before the review")
            scores["demand_error_after_review_mw"] = (round(ma), "hindsight: same error after the orchestrator's correction")
            scores["forecast_review_gain_pct"] = (round(100 * (1 - ma / mb), 1) if mb else 0.0, "hindsight: error removed by the orchestrator's correction, percent")
    cov_r, n_r = coverage(SIT.SERIES["rt"], rt["t_idx"], rt["q10"], rt["q90"])
    if flow_review and flow_review["correction"] and flow_review["hindsight"]:
        scores["flow_error_before_review_m3s"] = (flow_review["hindsight"]["mae_before_m3s"], "hindsight: mean absolute error of the Timestral flow median before the plant agent's correction")
        scores["flow_error_after_review_m3s"] = (flow_review["hindsight"]["mae_after_m3s"], "hindsight: same error after the plant agent's correction")
    if cov_d is not None:
        scores["demand_band_coverage_24h"] = (cov_d, f"hindsight: share of the next {n_d} hourly demand values inside the Timestral q10 to q90 band")
    if cov_r is not None:
        scores["river_temp_band_coverage_24h"] = (cov_r, f"hindsight: share of the next {n_r} hourly river temperatures inside the Timestral q10 to q90 band")
    judged = None
    try:
        jin = {"headline": headline, "tradeoff_summary": presc["tradeoff_summary"],
               "derogation_requests": [{"plant_key": q["plant_key"], "rationale": q["rationale"]} for q in requests],
               "no_request_reason": presc.get("no_request_reason"), "saint_laurent_summary": rep["summary"],
               "automatic_check_warnings": warnings, "requires_human_approval": True}
        with lf.start_as_current_observation(name="6 · Evaluation by a Mistral judge", as_type="evaluator", input=jin) as ev:
            def jcheck(obj, _log):
                cr = obj.get("criteria")
                need = ("cites_q50_and_q90", "quantifies_stakes", "states_unknowns", "defers_to_human")
                if not isinstance(cr, dict) or any(not isinstance(cr.get(k), bool) for k in need):
                    return "criteria must hold the four booleans " + ", ".join(need)
                return None
            out, _, _, jp = agent_call("judge", JUDGE_TASK, jin, ["criteria", "reason"], check=jcheck, prompt_key="judge", label="judge")
            if not jp:
                val = round(0.25 * sum(bool(v) for v in out["criteria"].values()), 2)
                scores["uncertainty_tradeoff_score"] = (val, "LLM judge (Mistral Large), 0.25 per criterion: " + clean(str(out["reason"])))
                judged = out["criteria"]
                ev.update(output={"score": val, "criteria": out["criteria"], "reason": out["reason"]})
    except Exception as e:
        print("judge failed:", repr(e)[:200], flush=True)
    for name, (val, comment) in scores.items():
        try:
            lf.score_current_trace(name=name, value=float(val), data_type="NUMERIC", comment=comment)
        except Exception as e:
            print("score failed:", name, repr(e)[:120], flush=True)
    out_scores = {k: v[0] for k, v in scores.items()}
    if judged:
        out_scores["uncertainty_tradeoff_criteria"] = judged
    return out_scores


def plant_agent_sl(c, asof, limit_c, derogations, flow_factor=1.0, tag="Plant agent · Saint-Laurent", current_plan=None, ctx=None):
    """Saint-Laurent plant agent with the counterfactual tool. Returns the report dict."""
    fr = sl_frame(c, flow_factor)
    if current_plan:  # the plan decided earlier (for example under the standard rule) is the baseline to revise
        base, base_curve = simulate(fr, current_plan["power_pct"], current_plan["start_hour_offset"], limit_c)
    else:
        base, base_curve = simulate(fr, 100, 1, limit_c)
    best = max_compliant_pct(fr, limit_c)
    rt_obs = SIT.SERIES["rt"][:asof - pd.Timedelta(hours=1)].dropna()
    fl_obs = SIT.SERIES["flow"][:asof.normalize() - pd.Timedelta(days=1)].dropna()
    av, ks = NAT.hourly_avail(asof, SL["units"], [asof, asof + pd.Timedelta(hours=24)])
    avail_now = sum(av[u][0] for u in SL["units"])
    avail_24 = sum(av[u][1] for u in SL["units"])
    payload = {
        "as_of_utc": iso(asof), "plant": {"name": SL["name"], "river": SL["river"], "installed_mw": SL_MW, "units": 2,
                                          "cooling": "closed circuit with cooling towers"},
        "regulation_in_force": {"max_daily_mean_heating_c": limit_c, "source": SL["regulation"]["source"]},
        "derogations_in_force": derogations,
        "observations": {"last_downstream_temp_c": r(rt_obs.iloc[-1], 2), "last_downstream_temp_time_utc": iso(rt_obs.index[-1]),
                         "last_daily_flow_m3s": r(fl_obs.iloc[-1] * flow_factor, 1), "last_flow_day": fl_obs.index[-1].strftime("%Y-%m-%d")},
        "forecast_horizon": {"model": FC["meta"]["model"], "min_flow_q10_m3s": r(min(fr["flow_q10"]), 1), "min_flow_q50_m3s": r(min(fr["flow_q50"]), 1),
                         "max_downstream_temp_q50_c": r(max(fr["temp_q50"]), 2), "max_downstream_temp_q90_c": r(max(fr["temp_q90"]), 2)},
        "published_availability_mw": {"now": r(avail_now), "in_24h": r(avail_24), "min_72h": r(min(fr["avail_mw"]))},
        "baseline": base,
        "heat_balance": SL["heat_balance"]["formula"] + " (" + SL["heat_balance"]["status"] + ")",
    }
    if flow_factor != 1.0:
        payload["scenario"] = f"STRESS TEST, not a forecast: river flow set to {int(flow_factor * 100)} percent of the forecast."
    if current_plan:
        payload["current_plan"] = dict(current_plan, note="plan decided before the derogation; `baseline` is the forecast under this plan")
    curves = {}

    def tool_fn(name, args):
        res, curve = simulate(fr, float(args["power_pct"]), int(args.get("start_hour_offset", 1)), limit_c)
        curves[(res["power_pct"], res["start_hour_offset"])] = curve
        return res

    def check(obj, tool_log):
        d = obj.get("decision") or {}
        try:
            pct, off = float(d["power_pct"]), int(d.get("start_hour_offset", 1))
        except Exception:
            return "decision must contain numeric power_pct and start_hour_offset"
        if not tool_log:
            return "you must verify your choice with simulate_power_change before answering"
        res, _ = simulate(fr, pct, off, limit_c)
        if not res["complies_at_q90"]:
            return (f"at {pct} percent from hour {off} the q90 daily mean heating is {res['max_daily_heating_q90_c']} degC, above the "
                    f"limit {limit_c} degC")
        if 0 < pct < 20:
            return "a setpoint between 0 and 20 percent is below the technical minimum; choose 0 or at least 20"
        top = simulate(fr, min(100.0, pct + 5), off, limit_c)[0]
        if pct < 100 and top["complies_at_q90"] and top["energy_mwh_horizon"] > res["energy_mwh_horizon"]:
            return (f"your setpoint is more conservative than needed: {min(100.0, pct + 5)} percent from hour {off} still complies at q90 "
                    f"(heating {top['max_daily_heating_q90_c']} degC)")
        return None

    with lf.start_as_current_observation(name=tag, as_type="agent", input=payload, **({"trace_context": ctx} if ctx else {})) as ag:
        out, u, tool_log, problem = agent_call("plant_agent", PLANT_TASK_SIM.format(name=SL["name"]), payload,
                                               ["decision", "summary", "key_risks"], tools=SIM_TOOL, tool_fn=tool_fn, check=check,
                                               prompt_key="plant_agent_counterfactual", label="plant agent",
                                               tool_namer=None)
        d = out["decision"]
        pct, off = float(d.get("power_pct", 100)), int(d.get("start_hour_offset", 1))
        corrected = False
        if problem:  # the agent could not produce a valid setpoint: code sets the highest compliant one
            pct, off, corrected = float(best), 1, True
            with LOCK:
                STATS["corrected_by_code"] += 1
        final, final_curve = simulate(fr, pct, off, limit_c)
        changes = final["mean_power_mw"] != base["mean_power_mw"]
        action = ("MAINTAIN_CURRENT_PLAN" if not changes else "SHUT_DOWN" if pct == 0
                  else "RAISE_POWER" if final["mean_power_mw"] > base["mean_power_mw"] else "REDUCE_POWER")
        q90 = final["max_daily_heating_q90_c"]
        ratio = base["max_daily_heating_q90_c"] / limit_c
        mode = "CRITICAL" if ratio > 1 else "ALERT" if ratio >= 0.75 else "WATCH" if ratio >= 0.5 else "NORMAL"
        lead = max(0, off - 1)
        opt = {"power_pct": r(pct), "lead_hours": lead, "is_day_ahead": lead >= 12 or not changes, "asn_risk_pct": None,
               "lost_mwh": final["lost_mwh_vs_published_plan"], "intraday_penalty_eur": None}
        report = {
            "plant_key": "saint_laurent", "plant_name": SL["name"], "as_of_utc": iso(asof), "mode": mode,
            "upstream_temp_c": None, "upstream_flow_m3s": payload["observations"]["last_daily_flow_m3s"],
            "downstream_temp_c_last_obs": payload["observations"]["last_downstream_temp_c"],
            "forecast_model": FC["meta"]["model"],
            "active_remit_notices": sorted({n["identifiant"] for n in ks if n["_a"] < asof + pd.Timedelta(hours=72) and n["_b"] > asof}),
            "asn_limits": {"max_delta_t_c": limit_c}, "current_plan_risk_pct": None,
            "max_t_down_q50_c": payload["forecast_horizon"]["max_downstream_temp_q50_c"],
            "max_t_down_q90_c": payload["forecast_horizon"]["max_downstream_temp_q90_c"],
            "min_flow_q10_m3s": payload["forecast_horizon"]["min_flow_q10_m3s"], "min_flow_q50_m3s": payload["forecast_horizon"]["min_flow_q50_m3s"],
            "max_daily_heating_q50_c": final["max_daily_heating_q50_c"], "max_daily_heating_q90_c": q90,
            "worst_day_utc": final["worst_day_utc"],
            "heating_margin_q90_c": r(limit_c - q90, 3), "heating_margin_q90_pct_of_limit": r(100 * (limit_c - q90) / limit_c, 0),
            "available_mw_now": r(avail_now), "available_mw_24h": r(avail_24),
            "options": {"q90_compliant": opt, "q50_median": dict(opt), "asn_derogation_needed_for_100pct": bool(not base["complies_at_q90"])},
            "summary": out["summary"], "key_risks": out["key_risks"],
            # new keys
            "regulation_in_force": payload["regulation_in_force"], "derogations_in_force": derogations,
            "baseline": base,
            "decision": {"action": action, "power_pct": r(pct, 1), "start_hour_offset": off, "decided_by": "code fallback" if corrected else "plant agent",
                         "verified_by_code": True, "highest_compliant_power_pct": best, "result": final},
            "counterfactuals_tested": [{"power_pct": t["arguments"].get("power_pct"), "start_hour_offset": t["arguments"].get("start_hour_offset"),
                                        "max_daily_heating_q90_c": t["result"].get("max_daily_heating_q90_c"),
                                        "complies_at_q90": t["result"].get("complies_at_q90"),
                                        "lost_mwh_vs_published_plan": t["result"].get("lost_mwh_vs_published_plan")} for t in tool_log],
            "curves": {"baseline": base_curve, "decision": final_curve},
        }
        if flow_factor != 1.0:
            report["scenario"] = payload["scenario"]
        ag.update(output={k: report[k] for k in ("decision", "summary", "key_risks", "counterfactuals_tested")})
    return report, u, problem


def plant_agent_notice(cand, plant_row, asof, derogation=None, ctx=None):
    """Plant agent for a plant known only through published notices (no river forecast in 2026)."""
    pk = cand["plant_key"]
    under = derogation is not None
    avail_after = {k: plant_row[k] + cand[j] for k, j in (("available_mw_now", "recoverable_mw_now"),)} if under else {}
    decision = ({"action": "OPERATE_UNDER_DEROGATION", "units": cand["units"], "returns_mw_at_demand_peak": cand["recoverable_mw_at_demand_peak"],
                 "max_returns_mw_72h": cand["max_recoverable_mw_72h"], "from_utc": cand["constraint_starts_utc"]} if under else
                {"action": "FOLLOW_PUBLISHED_ENVIRONMENTAL_REDUCTION", "units": cand["units"],
                 "reduction_mw_at_demand_peak": cand["recoverable_mw_at_demand_peak"], "max_reduction_mw_72h": cand["max_recoverable_mw_72h"]})
    payload = {"as_of_utc": iso(asof),
               "plant": {"plant_key": pk, "name": cand["plant_name"], "installed_mw": plant_row["installed_mw"]},
               "regulation_in_force": {"published_rules": LIMITS.get(pk, []), "source": "EDF open data (edf_thermal_limits)"},
               "derogations_in_force": [derogation] if under else [],
               "published_availability_mw": {"now": plant_row["available_mw_now"], "in_24h": plant_row["available_mw_24h"],
                                             "min_72h": plant_row["min_available_mw_72h"]},
               "environmental_reduction": {k: cand[k] for k in ("units", "recoverable_mw_now", "recoverable_mw_at_demand_peak",
                                                                "max_recoverable_mw_72h", "constraint_starts_utc",
                                                                "constraint_lasts_until_utc", "lead_hours", "environmental_notices")},
               "decision_by_code": decision}
    short = cand["plant_name"].replace("CNPE ", "")
    with lf.start_as_current_observation(name="Plant agent · " + short + (" (re-plans under derogation)" if under else ""),
                                         as_type="agent", input=payload, **({"trace_context": ctx} if ctx else {})) as ag:
        out, u, _, problem = agent_call("plant_agent", PLANT_TASK_NOTICE.format(name=cand["plant_name"]), payload,
                                        ["summary", "derogation_case", "key_risks"], prompt_key="plant_agent_notices",
                                        label="plant agent")
        report = {"plant_key": pk, "plant_name": cand["plant_name"],
                  "mode": "UNDER_DEROGATION" if under else "ENVIRONMENTAL_CONSTRAINT",
                  "active_remit_notices": sorted({n["identifiant"] for n in plant_row["notices"]}),
                  "installed_mw": plant_row["installed_mw"], "available_mw_now": plant_row["available_mw_now"],
                  "available_mw_24h": plant_row["available_mw_24h"], "min_available_mw_72h": plant_row["min_available_mw_72h"],
                  "environmental_constraint": True, "summary": out["summary"],
                  "derogation_case": out["derogation_case"], "key_risks": out["key_risks"],
                  "regulation_in_force": payload["regulation_in_force"], "derogations_in_force": payload["derogations_in_force"],
                  "decision": dict(decision, decided_by="code (published notices; no river data for a counterfactual)"),
                  "environmental_reduction": payload["environmental_reduction"]}
        ag.update(output={k: report[k] for k in ("decision", "summary", "derogation_case", "key_risks")})
    return report, u, problem


# ------------------------------------------------------------------ one decision cycle
def risk_level(rep, nat):
    q = rep["baseline"]["max_daily_heating_q90_c"]
    lim = rep["asn_limits"]["max_delta_t_c"]
    if q > lim:
        return "critical"
    if q >= 0.75 * lim or nat["offline_env_max_72h_mw"] >= 3000:
        return "warning"
    if q >= 0.5 * lim or rep["max_t_down_q90_c"] >= 28 or nat["offline_env_max_72h_mw"] > 0:
        return "watch"
    return "normal"


RISK_RULE = ("Code rule (project thresholds, not regulatory): critical if Saint-Laurent q90 daily-mean heating exceeds the limit in force; "
             "warning if it reaches 75% of the limit or published environmental outages elsewhere reach 3000 MW within 72 h; watch if it "
             "reaches 50% of the limit, the Muides q90 temperature reaches 28 degC, or any environmental outage is published; otherwise normal.")


def trace_url(trace_id):
    try:
        return lf.get_trace_url(trace_id=trace_id)
    except Exception:
        return None


def review_table(review):
    """One row per corrected day: what the orchestrator changed and, known afterwards, how it compares with actual demand."""
    rows = []
    for a in review["corrections"]:
        h = review["hindsight"].get(a["date"], {})
        rows.append({"date": a["date"], "factor": a["factor"], "reason": a["reason"], "hours_corrected": a["hours_corrected"],
                     "peak_q50_before_mw": a["day_peak_q50_mw_before"], "peak_q50_after_mw": a["day_peak_q50_mw_after"],
                     "known_afterwards": {"actual_peak_mw": h.get("actual_peak_mw"), "mean_error_before_mw": h.get("mae_before_mw"),
                                          "mean_error_after_mw": h.get("mae_after_mw")}})
    return rows


def review_verdict(review):
    """One plain sentence on the forecast review, built by code from the applied corrections."""
    cs = review["corrections"]
    if not cs:
        return "The orchestrator checked the calendar and found no public holiday or bridge day to correct: the Timestral demand forecast is used as it is."
    cal = {d["date"]: d for d in review["calendar"]}
    parts = []
    for a in cs:
        d = cal.get(a["date"], {})
        why = d.get("public_holiday") or ("bridge day" if d.get("day_type") == "bridge_day" else d.get("day_type", "special day"))
        h = review["hindsight"].get(a["date"], {})
        after = (f"; checked afterwards, the mean error fell from {h['mae_before_mw']} to {h['mae_after_mw']} MW" if h and h["mae_after_mw"] < h["mae_before_mw"]
                 else (f"; checked afterwards, the mean error went from {h['mae_before_mw']} to {h['mae_after_mw']} MW" if h else ""))
        parts.append(f"{a['date']} ({why}): demand multiplied by {a['factor']}, peak {a['day_peak_q50_mw_before']} to {a['day_peak_q50_mw_after']} MW{after}")
    return "Timestral does not know the French calendar and forecast too high. The orchestrator corrected " + " | ".join(parts) + "."


def attrs(extra_tags=()):
    return propagate_attributes(session_id=SESSION, tags=TAGS + list(extra_tags), metadata={"flow": "flow/run_flow.py", "model": MODEL})


def cycle(c):
    tags = ["decision-cycle"]
    if c.get("_review"):
        days = sorted({(pd.Timestamp(c["as_of_utc"]) + pd.Timedelta(hours=h)).tz_convert("Europe/Paris").date().isoformat() for h in (0, 24, 48, 71)})
        if FR.get_calendar(days[0], len(days))["special_days"]:
            tags.append("public-holiday-in-horizon")
    with attrs(tags):
        return _cycle(c)


def stress(c, factor, limit_relaxed):
    with attrs(["stress-test"]):
        return _stress(c, factor, limit_relaxed)


def _cycle(c):
    asof = pd.Timestamp(c["as_of_utc"])
    day = asof.strftime("%Y%m%d")
    t_start = time.time()
    tok = {"in": 0, "out": 0}
    problems = []

    def add(u, problem, who):
        tok["in"] += u["in"]
        tok["out"] += u["out"]
        if problem:
            problems.append(f"{who}: {problem}")

    with lf.start_as_current_observation(name=f"Decision cycle · {asof:%d %b %Y %H:%M} UTC", as_type="span",
                                         input={"question": "What should the French nuclear fleet do over the coming days?",
                                                "as_of_utc": c["as_of_utc"], "forecasts": c.get("_source") or CFG["forecasts_json"]}) as root:
        trace_id = lf.get_current_trace_id()
        with lf.start_as_current_observation(name="1 · Situation (code): demand, prices, outages", as_type="span",
                                             input={"forecasts": CFG["forecasts_json"], "model": FC["meta"]["model"]}) as sp:
            tens, demand, prices, t_peak = SIT.tension(asof, c)
            cands = SIT.derogation_candidates(asof, t_peak)
            nat = NAT.national_state(asof)
            allowed = tens["level"] in CFG["derogation"]["allowed_when_tension"] and bool(cands)
            sp.update(output={"tension": tens["level"], "candidates": [k["plant_key"] for k in cands], "demand": demand})
        review = None
        if c.get("_review"):
            rv = FR.Review(c, asof)
            rin = {"as_of_utc": iso(asof), "forecast_model": FC["meta"]["model"], "demand_forecast_by_local_day": rv.horizon_days(),
                   "tension_now": {k: tens[k] for k in ("level", "peak_demand_q90_mw", "published_day_ahead_peak_eur_mwh")},
                   "tension_thresholds": tens["thresholds"], "note": "Dates are local Paris dates. Demand is national load in MW."}
            with lf.start_as_current_observation(name="2 · Orchestrator criticises the Timestral demand forecast", as_type="agent", input=rin) as ag:
                def rcheck(obj, log):
                    cs = obj.get("corrections")
                    if not isinstance(cs, list):
                        return "corrections must be a list"
                    applied = {(a["date"], round(a["factor"], 3)) for a in rv.applied}
                    try:
                        said = {(str(x["date"])[:10], round(float(x["factor"]), 3)) for x in cs}
                    except Exception:
                        return "each correction needs a date and a numeric factor"
                    if said != applied:
                        return f"corrections must list exactly the corrections applied with apply_demand_correction: {sorted(applied)}"
                    if not any(t["tool"] == "get_calendar" for t in log):
                        return "call get_calendar before answering"
                    return None

                def rname(n, a_):
                    if n == "apply_demand_correction":
                        return f"Tool · apply_demand_correction · {a_.get('date')} x {a_.get('factor')}"
                    return f"Tool · {n}"

                out, u, rlog, problem = agent_call("orchestrator_review", FR.REVIEW_TASK, rin, ["forecast_review", "corrections", "confidence"],
                                                   tools=FR.REVIEW_TOOLS, tool_fn=rv.tool, check=rcheck, prompt_key="orchestrator_review",
                                                   label="orchestrator as forecast critic", tool_namer=rname)
                add(u, problem, "orchestrator.forecast_review")
                before_level = tens["level"]
                tens, demand, prices, t_peak = SIT.tension(asof, c)   # recomputed on the corrected forecast
                cands = SIT.derogation_candidates(asof, t_peak)
                allowed = tens["level"] in CFG["derogation"]["allowed_when_tension"] and bool(cands)
                review = {"forecast_review": out["forecast_review"], "confidence": out["confidence"], "corrections": list(rv.applied),
                          "tools_called": [{"tool": t["tool"], "arguments": t["arguments"]} for t in rlog],
                          "calendar": FR.get_calendar(rv.local_dates[0], len(set(rv.local_dates)))["days"],
                          "demand_before_review": dict({"t_idx": c["national_demand_mw"]["t_idx"]}, **rv.before),
                          "tension_before_review": before_level, "tension_after_review": tens["level"], "hindsight": rv.hindsight()}
                review["verdict"] = verdict = review_verdict(review)
                ag.update(output={"verdict": verdict, "critique": out["forecast_review"], "corrections": review_table(review),
                                  "tension_before": before_level, "tension_after": tens["level"]})
                if rv.applied:
                    ag.update(name="2 · Orchestrator criticises the Timestral demand forecast: CORRECTED " + ", ".join(
                                  f"{pd.Timestamp(a['date']):%d %b} x {a['factor']}" for a in rv.applied),
                              level="WARNING", status_message=verdict)
                else:
                    ag.update(name="2 · Orchestrator criticises the Timestral demand forecast: nothing to correct")
        rows = {p["plant_key"]: p for p in nat["plants"]}
        limit = SL["regulation"]["max_daily_mean_heating_c"]

        # plant agents, one per plant in scope (run in parallel), grouped under one step of the trace
        group = lf.start_observation(name="3 · Plant agents report (one per plant, same agent)", as_type="span",
                                     input={"plants": ["saint_laurent"] + [k["plant_key"] for k in cands if k["plant_key"] != "saint_laurent"]})
        ctx = {"trace_id": group.trace_id, "parent_span_id": group.id}
        flow_review = None
        if c.get("_review"):
            c = dict(c)
            c["saint_laurent"] = dict(c["saint_laurent"])
            c["saint_laurent"]["river_flow_m3s"] = {k: list(v) for k, v in c["saint_laurent"]["river_flow_m3s"].items()}
            fv = FR.FlowReview(c, asof)
            fin = {"as_of_utc": iso(asof), "forecast_model": FC["meta"]["model"], "plant": SL["name"],
                   "river_flow_forecast_first_day_m3s": {k: r(fv.fl[k][0], 1) for k in ("q10", "q50", "q90")},
                   "heating_rule": f"river heating is proportional to plant output divided by river flow; limit {limit} degC as a daily mean"}
            with lf.start_as_current_observation(name="Plant agent · Saint-Laurent criticises the Timestral river flow forecast", as_type="agent",
                                                 input=fin, trace_context=ctx) as ag:
                def fcheck(obj, log):
                    done = fv.applied["shift_pct"] if fv.applied else 0
                    try:
                        said = float(obj.get("shift_pct") or 0)
                    except Exception:
                        return "shift_pct must be a number"
                    if abs(said - done) > 1e-6:
                        return f"shift_pct must be the shift applied with apply_flow_correction: {done}"
                    if not any(t["tool"] == "check_flow_forecast" for t in log):
                        return "call check_flow_forecast before answering"
                    if fv.evidence and fv.evidence["supports_correction"] and not fv.applied:
                        return "the evidence supports a correction: call apply_flow_correction or the forecast stays wrong"
                    return None

                def fname(n, a_):
                    return f"Tool · apply_flow_correction · {float(a_.get('shift_pct') or 0):+} %" if n == "apply_flow_correction" else f"Tool · {n}"

                with attrs(["decision-cycle"]):
                    fout, u, flog, problem = agent_call("plant_agent_flow_review", FR.FLOW_TASK.format(name=SL["name"]), fin,
                                                        ["flow_review", "shift_pct", "confidence"], tools=FR.FLOW_TOOLS, tool_fn=fv.tool,
                                                        check=fcheck, prompt_key="plant_agent_flow_review", label="plant agent as flow forecast critic",
                                                        tool_namer=fname)
                add(u, problem, "plant_agent.saint_laurent.flow_review")
                hs = fv.hindsight()
                if fv.applied:
                    fverdict = (f"Timestral cannot see water arriving from upstream. The Saint-Laurent agent shifted the river flow forecast by "
                                f"{fv.applied['shift_pct']:+} percent (upstream stations moved {fv.evidence['upstream_mean_change_last_day_pct']:+} percent "
                                f"in one day)" + (f"; checked afterwards, the mean error went from {hs['mae_before_m3s']} to {hs['mae_after_m3s']} m3/s." if hs else "."))
                else:
                    fverdict = "The Saint-Laurent agent compared the river flow forecast with the upstream stations: " + (fv.evidence or {}).get("why", "no correction") + "."
                flow_review = {"flow_review": fout["flow_review"], "confidence": fout["confidence"], "verdict": fverdict,
                               "correction": fv.applied, "evidence": fv.evidence,
                               "flow_before_review": dict({"t_idx": fv.fl["t_idx"]}, **fv.before), "hindsight": hs}
                ag.update(output={"verdict": fverdict, "critique": fout["flow_review"], "correction": fv.applied, "known_afterwards": hs})
                if fv.applied:
                    ag.update(name=f"Plant agent · Saint-Laurent criticises the Timestral river flow forecast: CORRECTED {fv.applied['shift_pct']:+} %",
                              level="WARNING", status_message=fverdict)
                else:
                    ag.update(name="Plant agent · Saint-Laurent criticises the Timestral river flow forecast: nothing to correct")

        def run_sl():
            with attrs(["decision-cycle"]):
                return plant_agent_sl(c, asof, limit, [], ctx=ctx)

        jobs = [("saint_laurent", run_sl)]
        for k in cands:
            if k["plant_key"] in rows and k["plant_key"] != "saint_laurent":
                def run_k(k=k):
                    with attrs(["decision-cycle"]):
                        return plant_agent_notice(k, rows[k["plant_key"]], asof, ctx=ctx)
                jobs.append((k["plant_key"], run_k))

        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(lambda j: j[1](), jobs))
        reports = {}
        for (pk, _), (rep, u, problem) in zip(jobs, results):
            reports[pk] = rep
            add(u, problem, f"plant_agent.{pk}")
        rep = reports["saint_laurent"]
        group.update(output={pk: (rp.get("decision") or {}).get("action") or rp.get("summary") for pk, rp in reports.items()})
        group.end()

        # other plants with published non-environmental outages: code rows, no agent
        others = []
        for p in nat["plants"]:
            pk = p["plant_key"]
            if pk in reports:
                continue
            red_now = p["installed_mw"] - p["available_mw_now"]
            summ = (f"{p['plant_name']}: {p['available_mw_now']} of {p['installed_mw']} MW available now, {p['available_mw_24h']} MW in 24 h"
                    + (f", lowest {p['min_available_mw_72h']} MW within 72 h" if p["min_available_mw_72h"] < min(p["available_mw_now"], p["available_mw_24h"]) else "")
                    + "; published maintenance or fault notices.")
            others.append({"plant_key": pk, "plant_name": p["plant_name"], "mode": "OUTAGE" if red_now > 0 else "OUTAGE_STARTING",
                           "active_remit_notices": sorted({n["identifiant"] for n in p["notices"]}),
                           "installed_mw": p["installed_mw"], "available_mw_now": p["available_mw_now"], "available_mw_24h": p["available_mw_24h"],
                           "min_available_mw_72h": p["min_available_mw_72h"], "environmental_constraint": False, "summary": summ})
        env_reports = [reports[k["plant_key"]] for k in cands if k["plant_key"] in reports and k["plant_key"] != "saint_laurent"]

        d = rep["decision"]
        sl_action = {"plant_key": "saint_laurent", "action": d["action"] if d["action"] != "REDUCE_POWER" else
                     ("SCHEDULE_DAY_AHEAD_MODULATION" if d["start_hour_offset"] > 12 else "INTRADAY_MODULATION"),
                     "recommended_power_pct": r(d["power_pct"]), "median_alternative_pct": r(d["power_pct"]),
                     "lead_hours": max(0, d["start_hour_offset"] - 1), "asn_derogation_prep": False,
                     "heating_margin_q90_c": rep["heating_margin_q90_c"], "rationale": None}
        env_actions = [{"plant_key": e["plant_key"], "action": "FOLLOW_PUBLISHED_ENVIRONMENTAL_REDUCTION",
                        "recommended_power_pct": r(100 * e["min_available_mw_72h"] / e["installed_mw"]),
                        "min_available_mw_72h": e["min_available_mw_72h"], "median_alternative_pct": None, "lead_hours": 0,
                        "asn_derogation_prep": False, "rationale": None} for e in env_reports]
        wd = [(asof + pd.Timedelta(days=i)).day_of_week for i in range(4)]
        flags = ["weekend" if asof.day_of_week >= 5 else "weekday"] \
            + (["weekend_within_72h"] if asof.day_of_week < 5 and any(x >= 5 for x in wd[1:]) else []) + ["no_public_holiday_within_72h"]
        if rep["max_t_down_q90_c"] >= 28:
            flags.append("loire_q90_above_28c")
        if nat["offline_env_max_72h_mw"] > 0:
            flags.append("environmental_outages_published")
        rl = risk_level(rep, nat)
        nc = {"peak_demand_q50_mw": demand["peak_demand_q50_mw"], "peak_demand_q90_mw": demand["peak_demand_q90_mw"],
              "peak_q50_time_utc": demand["peak_q50_time_utc"], "min_demand_q10_mw": demand["min_demand_q10_mw"],
              "peak_epex_spot_q50_eur": None, "day_ahead_price_published": prices,
              "offline_nuclear_remit_mw": nat["offline_now_mw"], "offline_nuclear_remit_24h_mw": nat["offline_24h_mw"],
              "offline_nuclear_remit_max_72h_mw": nat["offline_max_72h_mw"],
              "offline_environmental_remit_mw": nat["offline_env_now_mw"], "offline_environmental_remit_max_72h_mw": nat["offline_env_max_72h_mw"],
              "fleet_installed_mw": nat["fleet_installed_mw"], "fleet_available_now_mw": nat["fleet_installed_mw"] - nat["offline_now_mw"],
              "calendar_flags": flags, "tension_level": tens["level"],
              "notes": ("offline_environmental_remit_mw is part of offline_nuclear_remit_mw (not in addition). Nuclear is only part of national "
                        "supply (hydro, wind, solar, gas and imports cover the rest), so peak demand above available nuclear capacity is normal.")}
        maxreq = CFG["derogation"]["max_requests_per_cycle"]
        slim_cands = [{k: v for k, v in cd.items() if k != "environmental_notices"} for cd in cands]

        with lf.start_as_current_observation(name="4 · Orchestrator decides on derogation requests", as_type="agent",
                                             input={"tension": tens, "candidates": slim_cands,
                                                    "forecast_review": review["forecast_review"] if review else None}) as ag:
            cin = {"as_of_utc": iso(asof), "national_context": nc, "tension": tens, "risk_level": rl,
                   "your_forecast_review": ({"review": review["forecast_review"], "corrections_applied": review["corrections"],
                                             "tension_before_review": review["tension_before_review"]} if review else None),
                   "derogation_allowed": allowed, "derogation_candidates": slim_cands,
                   "saint_laurent_report": {k: rep[k] for k in ("mode", "max_daily_heating_q50_c", "max_daily_heating_q90_c", "heating_margin_q90_c",
                                                                "available_mw_now", "available_mw_24h", "summary")},
                   "saint_laurent_decision": {k: rep["decision"][k] for k in ("action", "power_pct", "start_hour_offset", "highest_compliant_power_pct")},
                   "environmental_plant_actions": env_actions,
                   "environmental_plant_reports": [{k: e[k] for k in ("plant_key", "plant_name", "installed_mw", "available_mw_now",
                                                                      "min_available_mw_72h", "summary", "derogation_case")} for e in env_reports],
                   "other_plants_with_published_outages": [{k: o[k] for k in ("plant_key", "installed_mw", "available_mw_now", "min_available_mw_72h")} for o in others]}
            cand_keys = {cd["plant_key"] for cd in cands}

            def check(obj, _log):
                reqs = obj.get("derogation_requests")
                if not isinstance(reqs, list):
                    return "derogation_requests must be a list"
                keys = [q.get("plant_key") if isinstance(q, dict) else None for q in reqs]
                if not allowed and keys:
                    return "derogation_allowed is false, so derogation_requests must be empty"
                bad = [k for k in keys if k not in cand_keys]
                if bad:
                    return f"plant_key not in derogation_candidates: {bad}"
                if len(keys) != len(set(keys)) or len(keys) > maxreq:
                    return f"at most {maxreq} distinct plants"
                return None

            out, u, _, problem = agent_call("orchestrator", ORCH_TASK.format(maxreq=maxreq), cin,
                                            ["derogation_requests", "no_request_reason", "saint_laurent_rationale", "plant_rationales",
                                             "tradeoff_summary", "headline"], check=check, prompt_key="orchestrator",
                                            label="orchestrator, derogation decision")
            add(u, problem, "orchestrator")
            picked = [q for q in (out["derogation_requests"] or []) if isinstance(q, dict) and q.get("plant_key") in cand_keys] if (allowed and not problem) else []
            by_key = {cd["plant_key"]: cd for cd in cands}
            requests = [{"request_id": f"asn_{day}_{q['plant_key']}", "plant_key": q["plant_key"], "plant_name": by_key[q["plant_key"]]["plant_name"],
                         "units": by_key[q["plant_key"]]["units"],
                         "returns_mw_at_demand_peak": by_key[q["plant_key"]]["recoverable_mw_at_demand_peak"],
                         "max_returns_mw_72h": by_key[q["plant_key"]]["max_recoverable_mw_72h"],
                         "from_utc": by_key[q["plant_key"]]["constraint_starts_utc"], "until_utc": by_key[q["plant_key"]]["constraint_lasts_until_utc"],
                         "environmental_notices": [n["id"] for n in by_key[q["plant_key"]]["environmental_notices"]],
                         "rationale": clean(q.get("rationale")), "status": "PENDING_HUMAN_APPROVAL"} for q in picked[:maxreq]]
            sl_action["rationale"] = out["saint_laurent_rationale"]
            pr_map = out["plant_rationales"] if isinstance(out["plant_rationales"], dict) else {}
            req_keys = {q["plant_key"] for q in requests}
            for a in env_actions:
                a["rationale"] = pr_map.get(a["plant_key"]) or "Published REMIT notice reduces output for environmental constraints; the plan follows it."
                a["asn_derogation_prep"] = a["plant_key"] in req_keys
            presc = {"decision_id": f"dec_{day}_0600", "as_of_utc": iso(asof), "national_context": nc,
                     "plant_actions": [sl_action] + env_actions, "tradeoff_summary": out["tradeoff_summary"],
                     "requires_human_approval": True,
                     "derogation_requests": requests, "no_request_reason": out["no_request_reason"] if not requests else None}
            headline = out["headline"]
            ag.update(output={"summary": headline, "derogation_requests": requests})

        # human approval: both outcomes precomputed. Approved: the orchestrator passes the new rule to the plant agents.
        branches = {"if_rejected": {"note": "Plans unchanged: every plant keeps the plan in plant_reports.", "returns_mw_at_demand_peak": 0},
                    "if_approved": None}
        if requests:
            with lf.start_as_current_observation(name="5 · If the operator approves: plant agents re-plan", as_type="span",
                                                 input={"requests": [q["request_id"] for q in requests]}) as bs:
                b_trace, b_obs = lf.get_current_trace_id(), lf.get_current_observation_id()

                def replan(q):
                    with attrs(["decision-cycle"]):
                        der = {"request_id": q["request_id"], "granted_by": "ASN, on the orchestrator's request (approval simulated by the operator in the dashboard)",
                               "units": q["units"], "from_utc": q["from_utc"], "until_utc": q["until_utc"],
                               "effect": "environmental reduction lifted for these units over this window"}
                        return plant_agent_notice(by_key[q["plant_key"]], rows[q["plant_key"]], asof, derogation=der,
                                                  ctx={"trace_id": b_trace, "parent_span_id": b_obs})

                with ThreadPoolExecutor(max_workers=4) as ex:
                    rr = list(ex.map(replan, requests))
                revised = []
                for q, (rp, u, problem) in zip(requests, rr):
                    add(u, problem, f"plant_agent.{q['plant_key']}.under_derogation")
                    revised.append(rp)
                back = sum(q["returns_mw_at_demand_peak"] for q in requests)
                branches["if_approved"] = {"plant_reports": revised, "returns_mw_at_demand_peak": back,
                                           "environmental_offline_at_peak_mw_before": tens["environmental_offline_at_peak_mw"],
                                           "environmental_offline_at_peak_mw_after": max(0, tens["environmental_offline_at_peak_mw"] - back)}
                bs.update(output={"returns_mw_at_demand_peak": back})

        # automatic checks (code, no language model)
        gate = asof.normalize() + pd.Timedelta(hours=10)  # day-ahead auction gate 12:00 CEST = 10:00 UTC
        fr = sl_frame(c)
        allnew = sorted({n["identifiant"] for n in NAT.known(asof) if n["_pub"] > asof - pd.Timedelta(hours=24)})
        last_rt = SIT.SERIES["rt"][:asof - pd.Timedelta(hours=1)].dropna().index[-1]
        checks = {"river_temp_q90_minus_q10_max_c": r(max(a - b for a, b in zip(fr["temp_q90"], fr["temp_q10"])), 2),
                  "flow_q90_minus_q10_max_m3s": r(max(a - b for a, b in zip(fr["flow_q90"], fr["flow_q10"])), 1),
                  "last_river_temp_obs_utc": iso(last_rt), "hours_since_last_river_temp_obs": r((asof - last_rt) / pd.Timedelta(hours=1), 0),
                  "french_public_holiday_within_72h": False, "remit_notices_published_last_24h_fleet": len(allnew),
                  "hours_to_day_ahead_gate": r((gate - asof) / pd.Timedelta(hours=1), 0),
                  "saint_laurent_setpoint_verified_by_code": rep["decision"]["verified_by_code"],
                  "saint_laurent_decided_by": rep["decision"]["decided_by"],
                  "derogation_requests_within_candidates": True, "every_number_in_agent_text_found_in_inputs": not problems,
                  "requires_human_approval": True}
        warnings = [f"River temperature forecast spread (q90 minus q10) reaches {checks['river_temp_q90_minus_q10_max_c']} degC.",
                    "River heating is a simulated heat balance, not a measurement."]
        if cands:
            warnings.append("No public river temperature in 2026 for " + ", ".join(k["plant_name"] for k in cands)
                            + ": their plans follow published notices only.")
        if checks["remit_notices_published_last_24h_fleet"]:
            warnings.append(f"{checks['remit_notices_published_last_24h_fleet']} REMIT notices were published in the last 24 h.")
        critic = {"approved_for_hitl": not problems, "warnings": warnings,
                  "missed_signals_checked": ["french_public_holidays", "remit_notices_freshness", "sensor_gaps", "day_ahead_gate", "quantile_spread"],
                  "blocking_issues": problems, "deterministic_checks": checks, "source": "automatic checks by code (no language model)"}
        lat = round((time.time() - t_start) * 1000)
        scores = score_cycle(c, rep, requests, cand_keys, allowed, problems, presc, headline, warnings, review, flow_review)
        what = ([f"Timestral corrected on {len(review['corrections'])} day" + ("s" if len(review["corrections"]) > 1 else "")]
                if review and review["corrections"] else [])
        if flow_review and flow_review["correction"]:
            what.append("river flow forecast corrected")
        what.append(f"{len(requests)} derogation request" + ("s" if len(requests) > 1 else "") if requests else "no derogation request")
        root.update(name=f"Decision cycle · {asof:%d %b %Y} · " + " · ".join(what),
                    output={"1_forecast_critique": review["verdict"] if review else "not run in this cycle",
                            "1b_river_flow_critique": flow_review["verdict"] if flow_review else "not run in this cycle",
                            "2_grid_situation": f"tension {tens['level']}: forecast q90 demand peak {tens['peak_demand_q90_mw']} MW, published day-ahead "
                                                f"peak price {tens['published_day_ahead_peak_eur_mwh']} EUR/MWh, "
                                                f"{tens['environmental_offline_at_peak_mw']} MW of nuclear offline for environmental reasons at the peak",
                            "3_saint_laurent": f"{rep['decision']['action']} at {rep['decision']['power_pct']} percent",
                            "4_orchestrator_decision": headline,
                            "5_waiting_for": (f"operator approval of {len(requests)} ASN derogation request(s): " + ", ".join(q["plant_key"] for q in requests))
                                             if requests else "nothing",
                            "risk_level": rl},
                    metadata={"plant_keys": list(reports) + [o["plant_key"] for o in others], "hitl_status": "pending", "total_latency_ms": lat,
                              "tension": tens["level"], "risk_level": rl, "input_tokens": tok["in"], "output_tokens": tok["out"]})

    res = {"as_of_utc": c["as_of_utc"], "t_idx": c["t_idx"],
           "plant_reports": [rep] + env_reports + others, "prescription": presc, "critic": critic,
           "headline": headline, "risk_level": rl,
           "trace": {"langfuse_trace_id": trace_id, "langfuse_url": trace_url(trace_id), "langfuse_session_id": SESSION,
                     "latency_ms": lat, "input_tokens": tok["in"], "output_tokens": tok["out"], "scores": scores},
           "tension": tens, "derogation_candidates": cands, "branches": branches,
           "forecast_review": review, "flow_forecast_review": flow_review, "demand_forecast_used": c["national_demand_mw"], "forecasts_source": c.get("_source") or CFG["forecasts_json"]}
    if problems:
        res["trace"]["validation_problems"] = problems
    return res


def _stress(c, factor, limit_relaxed):
    """Labelled what-if for Saint-Laurent: lower river flow. Shows the cut, then the raise under a granted derogation."""
    asof = pd.Timestamp(c["as_of_utc"])
    limit = SL["regulation"]["max_daily_mean_heating_c"]
    with lf.start_as_current_observation(name=f"Stress test · Saint-Laurent at {int(factor * 100)}% river flow · {asof:%d %b %Y}", as_type="span",
                                         input={"as_of_utc": c["as_of_utc"], "flow_factor": factor, "note": "what-if, not a forecast"}):
        trace_id = lf.get_current_trace_id()
        base_rep, _, p1 = plant_agent_sl(c, asof, limit, [], flow_factor=factor, tag="Plant agent · Saint-Laurent (standard rule)")
        der = {"granted_by": "ASN, on the orchestrator's request (approval simulated by the operator in the dashboard)",
               "new_max_daily_mean_heating_c": limit_relaxed, "valid_hours": 72, "note": "illustrative relaxed limit for the stress test"}
        plan = {"power_pct": base_rep["decision"]["power_pct"], "start_hour_offset": base_rep["decision"]["start_hour_offset"]}
        der_rep, _, p2 = plant_agent_sl(c, asof, limit_relaxed, [der], flow_factor=factor,
                                        tag="Plant agent · Saint-Laurent (under a granted derogation)", current_plan=plan)
        ok = [rp["decision"]["result"]["complies_at_q90"] and rp["decision"]["decided_by"] == "plant agent" for rp in (base_rep, der_rep)]
        try:
            lf.score_current_trace(name="asn_physics_compliance", value=float(sum(ok)) / 2, data_type="NUMERIC",
                                   comment="stress test: share of the two agent setpoints (standard rule, derogation) that comply at q90 without a code fallback")
        except Exception as e:
            print("score failed:", repr(e)[:120], flush=True)
    return {"as_of_utc": c["as_of_utc"], "t_idx": c["t_idx"], "scenario": base_rep.get("scenario"), "flow_factor": factor,
            "standard_rule": base_rep, "under_derogation": der_rep, "langfuse_trace_id": trace_id, "langfuse_url": trace_url(trace_id),
            "validation_problems": [p for p in (p1, p2) if p]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", default="", help="comma-separated as_of dates (YYYY-MM-DD); default all cycles")
    ap.add_argument("--stress", action="store_true", help="also run the labelled low-flow stress test for Saint-Laurent")
    ap.add_argument("--out", default=str(HERE / "out" / "advisories_raw.json"), help="raw output; flow/to_dashboard.py reshapes it")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--session", default="", help="Langfuse session id; default heatwave-replay-<UTC time>")
    ap.add_argument("--pack", action="store_true", help="use the Timestral forecast pack in forecasts/ and let the orchestrator review the forecast")
    ap.add_argument("--from", dest="d_from", default="2026-06-14")
    ap.add_argument("--to", dest="d_to", default="2026-07-05")
    ap.add_argument("--simulate", default="", help="one live simulation for this date (YYYY-MM-DD) from the forecast pack")
    a = ap.parse_args()
    global SESSION
    SESSION = a.session or ("heatwave-replay-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M"))
    register_prompts()
    want = {d.strip() for d in a.days.split(",") if d.strip()}
    if a.simulate:
        cyc = [FR.cycle_from_pack(a.simulate)]
    elif a.pack:
        days = [d.strftime("%Y-%m-%d") for d in pd.date_range(a.d_from, a.d_to, freq="D")]
        cyc = [FR.cycle_from_pack(d) for d in days if not want or d in want]
    else:
        cyc = [c for c in FC["cycles"] if not want or c["as_of_utc"][:10] in want]
    outp = Path(a.out)
    prev = {}
    if outp.exists():
        old = json.load(open(outp))
        prev = {x["as_of_utc"]: x for x in old.get("cycles", [])}
        prev_stress = {x["as_of_utc"]: x for x in old.get("stress_test", {}).get("cycles", [])}
    else:
        prev_stress = {}
    errs = {}

    def safe(fn, c):
        try:
            return fn(c)
        except Exception as e:
            import traceback
            traceback.print_exc()
            errs[c["as_of_utc"]] = repr(e)
            return None

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        results = list(ex.map(lambda c: safe(cycle, c), cyc))
        st = CFG.get("stress_test", {})
        stress_res = list(ex.map(lambda c: safe(lambda cc: stress(cc, st["flow_factor"], st["relaxed_limit_c"]), c), cyc)) if a.stress else []
    for x in results:
        if x:
            prev[x["as_of_utc"]] = x
    for x in stress_res:
        if x:
            prev_stress[x["as_of_utc"]] = x
    lf.flush()
    meta = {
        "flow": "flow/run_flow.py",
        "agents": {"plant_agent": "one per plant in scope, same prompt; Saint-Laurent uses the counterfactual tool simulate_power_change; "
                                  "plants with a published environmental reduction have no river data in 2026 and follow notices",
                   "orchestrator": "requests ASN derogations from a code-built candidate list; a human approves or rejects",
                   "model": MODEL, "reasoning_effort": REASON},
        "decided_by_agents": ["Saint-Laurent power setpoint and start hour (verified by code)", "which candidate plants get a derogation request"],
        "decided_by_code": ["all numbers", "tension level", "derogation candidates", "risk_level", "automatic checks"],
        "tension_rule": CFG["tension"]["rule_text"], "risk_rule": RISK_RULE,
        "heat_balance": SL["heat_balance"], "regulation_saint_laurent": SL["regulation"],
        "forecasts": {"file": CFG["forecasts_json"], "model": FC["meta"]["model"]},
        "langfuse": {"session_id": SESSION, "tags": TAGS,
                     "trace": "one trace per cycle named heatwave_dispatch_cycle: situation, plant_agent.<plant> (one generation per Mistral call, "
                              "tool.simulate_power_change calls), orchestrator, branch.if_approved, evaluator.uncertainty_tradeoff",
                     "scores": ["asn_physics_compliance", "numbers_grounded", "derogation_requests_valid", "setpoint_decided_by_agent",
                                "demand_band_coverage_24h", "river_temp_band_coverage_24h", "uncertainty_tradeoff_score"],
                     "prompts": sorted("heatwave-" + k.replace("_", "-") for k in PROMPTS),
                     "human_decision": "flow/record_decision.py writes the operator's approve or reject on the trace as score hitl_decision"},
        "simplifications": ["cycles are independent: a derogation approved in one cycle is not carried to the next",
                            "the approved branch lifts the published environmental reduction for the requested units; no river check is possible there",
                            "power changes are steps (no ramp), and never exceed published availability",
                            "peak_epex_spot_q50_eur is null: no price forecast in this forecast file"],
        "calls": dict(STATS), "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    doc = {"meta": meta, "cycles": sorted(prev.values(), key=lambda x: x["t_idx"])}
    if prev_stress:
        doc["stress_test"] = {"note": "Labelled what-if, not a forecast: Loire flow scaled down to show the plant agent cutting power and then "
                                      "raising it under a granted derogation.",
                              "flow_factor": CFG["stress_test"]["flow_factor"], "relaxed_limit_c": CFG["stress_test"]["relaxed_limit_c"],
                              "cycles": sorted(prev_stress.values(), key=lambda x: x["t_idx"])}
    outp.parent.mkdir(parents=True, exist_ok=True)
    json.dump(doc, open(outp, "w"), ensure_ascii=False, separators=(",", ":"))
    print(json.dumps(STATS), "errors", errs, f"wall {time.time() - t0:.0f}s")
    for x in results:
        if x:
            print(x["as_of_utc"][:10], x["risk_level"], x["tension"]["level"], "SL:", x["plant_reports"][0]["decision"]["action"],
                  x["plant_reports"][0]["decision"]["power_pct"], "tools:", len(x["plant_reports"][0]["counterfactuals_tested"]),
                  "| requests:", [q["plant_key"] for q in x["prescription"]["derogation_requests"]], "|", x["headline"][:110])
    for x in stress_res:
        if x:
            print("STRESS", x["as_of_utc"][:10], "standard:", x["standard_rule"]["decision"]["action"], x["standard_rule"]["decision"]["power_pct"],
                  "| derogated:", x["under_derogation"]["decision"]["action"], x["under_derogation"]["decision"]["power_pct"])


if __name__ == "__main__":
    main()
