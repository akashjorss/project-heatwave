"""Strict, sign-aware numeric grounding and regulatory critic extraction guards.

Fixes three reward-hacking loopholes in the original hackathon `flow/run_flow.py:bad_numbers()`:
  1. No blanket exemption for integers `0..31` (previously allowed hallucinated river temps
     like `29 °C`, `31 °C`, or fabricated percentages like `15%` to pass unchecked!).
  2. Never scrapes arbitrary digits out of opaque IDs, timestamps, station codes, or URLs.
  3. Preserves numeric sign (so flipping `+4.7%` to `-4.7%` is caught as a sign mismatch!).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any, Mapping, Sequence

# Keys holding opaque identifiers, timestamps, or legal citations whose embedded digits
# must NOT be added to the allowed numerical facts set.
METADATA_SKIP_KEYS = frozenset(
    {
        "id",
        "identifiant",
        "remit_id",
        "request_id",
        "decision_id",
        "notice_id",
        "raw_id",
        "run_id",
        "event_id",
        "station",
        "station_id",
        "temp_station_id",
        "flow_station_id",
        "series_key",
        "langfuse_trace_id",
        "langfuse_session_id",
        "langfuse_url",
        "source_url",
        "as_of_utc",
        "issued_utc",
        "timestamp",
        "timestamps_utc",
        "published_utc",
        "start_utc",
        "end_utc",
        "from_utc",
        "until_utc",
        "constraint_starts_utc",
        "constraint_lasts_until_utc",
        "last_downstream_temp_time_utc",
        "last_flow_day",
        "peak_q50_time_utc",
        "peak_q90_time_utc",
        "peak_hour_utc",
        "min_hour_utc",
        "weather_run_used_utc",
        "worst_day_utc",
        "worst_day_paris",
        "date",
        "dates",
        "causality_cutoff_date",
        "window_utc",
        "legal_ref",
        "source",
        "model",
        "forecast_model",
        "unit",
        "units",
        "tranche",
        "nom",
        "calendar_flags",
        "environmental_notices",
        "active_remit_notices",
        "t_idx",
    }
)

# Strings containing dates, times, reactor unit identifiers, or standard idiomatic phrases
# scrubbed before checking quantitative numbers in prose.
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?\b")
_TIME_HM_RE = re.compile(r"\b\d{1,2}:\d{2}(?:\s*(?:UTC|CEST|CET|Z))?\b", re.I)
_MONTH_DAY_RE = re.compile(
    r"\b(?:\d{1,2}\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2})(?:,?\s*\d{4})?\b",
    re.I,
)
_YEAR_RE = re.compile(r"\b(?:19\d{2}|20[2-3]\d)\b")
_UNIT_REF_RE = re.compile(
    r"\b(?:unit|units|reactor|reactors|tranche|tranches|step|day|cycle|q|p|asn|dc|no|n°)\s*[-#]?\s*\d+(?:\s*(?:and|,|&)\s*\d+)*\b",
    re.I,
)
_PLANT_UNIT_CODE_RE = re.compile(r"\b(?:[A-Z]{2,}(?:[\s\-][A-Z]+)*\s+[A-Z]?\d|B[12]|0\d{6,}|[A-Z]\d{8,})\b")
_LEGAL_ID_RE = re.compile(r"\b\d{4}-DC-\d{4,5}\b", re.I)
_IDIOM_RE = re.compile(r"\b(?:1\s+in\s+10|8\s+in\s+10|q10|q25|q50|q75|q90|d\+1|d\+2|d-1|j-1|j-7|h\+\d+)\b", re.I)
# Match signed numbers ONLY when `-` or `+` is unary (start of text, whitespace, `(`, `[`, `:`, `,`, `=`)
_NUM_TOKEN_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[:,=]))([+-])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"|(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
)
_COUNT_UNIT_AFTER_RE = re.compile(r"^\s*(?:days?|hours?|h\b|sites?|plants?|reactors?|units?|notices?|stations?|cycles?|requests?|simulations?|candidates?|km\b|percent\b|%|°c|degc|c\b|mw\b|mwh\b|gw\b|gwh\b|m3/s|m³/s|eur|€)", re.I)
_STRUCTURAL_COUNT_WORDS = re.compile(r"^\s*(?:days?|sites?|plants?|reactors?|units?|stations?|cycles?|requests?|simulations?|candidates?|hours?|h\b)\b", re.I)


@dataclass
class GroundingReport:
    grounded: bool
    ungrounded_tokens: list[str] = field(default_factory=list)
    sign_mismatches: list[str] = field(default_factory=list)
    checked_count: int = 0

    def to_problem_string(self) -> str | None:
        parts: list[str] = []
        if self.sign_mismatches:
            parts.append(f"sign mismatch on {self.sign_mismatches}")
        if self.ungrounded_tokens:
            parts.append(f"ungrounded numbers not in inputs/tools: {self.ungrounded_tokens}")
        return "; ".join(parts) if parts else None


def _add_numeric(val: float, allowed: set[float], *, allow_factor_pct: bool = True) -> None:
    if not math.isfinite(val):
        return
    allowed.add(float(val))
    # MW <-> GW conversions (preserving sign!)
    if abs(val) >= 100.0:
        allowed.add(float(val / 1000.0))
    # Multiplicative ratio <-> percent change conversions (e.g. factor 0.944 -> -5.6%, 5.6% lower)
    if allow_factor_pct and 0.5 <= val <= 1.5 and val != 1.0:
        delta_pct = (val - 1.0) * 100.0
        allowed.add(round(delta_pct, 4))
        allowed.add(round(abs(delta_pct), 4))  # prose like "lowered by 5.6%" writes positive magnitude


def extract_allowed_numbers(obj: Any, acc: set[float] | None = None, *, _key: str = "") -> set[float]:
    """Collect exact signed numerical values from payload/tool outputs, skipping opaque metadata."""
    allowed = acc if acc is not None else set()
    if _key in METADATA_SKIP_KEYS:
        return allowed
    if isinstance(obj, bool) or obj is None:
        return allowed
    if isinstance(obj, (int, float)):
        _add_numeric(float(obj), allowed)
        return allowed
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            extract_allowed_numbers(v, allowed, _key=str(k))
        return allowed
    if isinstance(obj, (list, tuple, set)):
        # Also allow list length as a small integer count (e.g., "3 candidates", "2 notices")
        allowed.add(float(len(obj)))
        for item in obj:
            extract_allowed_numbers(item, allowed, _key="")
        return allowed
    if isinstance(obj, str):
        # Only pull explicit quantitative numbers with physical units from rule/description strings
        cleaned = _scrub_non_quantities(obj)
        for m in re.finditer(r"([+-]?\d+(?:\.\d+)?)\s*(?:°c|degc|mw|mwh|gw|m3/s|m³/s|%|percent|eur/mwh|€/mwh)\b", cleaned, re.I):
            try:
                _add_numeric(float(m.group(1)), allowed, allow_factor_pct=False)
            except ValueError:
                pass
    return allowed


def _scrub_non_quantities(text: str) -> str:
    s = _ISO_DATE_RE.sub(" ", text)
    s = _LEGAL_ID_RE.sub(" ", s)
    s = _TIME_HM_RE.sub(" ", s)
    s = _MONTH_DAY_RE.sub(" ", s)
    s = _IDIOM_RE.sub(" ", s)
    s = _PLANT_UNIT_CODE_RE.sub(" ", s)
    s = _UNIT_REF_RE.sub(" ", s)
    s = _YEAR_RE.sub(" ", s)
    return s


def _matches(val: float, allowed: set[float]) -> bool:
    for a in allowed:
        # Strict sign parity: never let +4.7 match -4.7!
        if (val < 0 < a) or (a < 0 < val):
            continue
        # Tolerance accounts for 1-decimal rounding (0.051) or 0.6% relative rounding (e.g. 58.6 GW vs 58620 MW)
        tol = max(0.055, 0.006 * abs(a))
        if abs(val - a) <= tol:
            return True
    return False


def _matches_magnitude_only(val: float, allowed: set[float]) -> bool:
    if val == 0.0:
        return False
    return _matches(-val, allowed)


def collect_text_fields(obj: Any) -> list[str]:
    if isinstance(obj, Mapping):
        return [t for v in obj.values() for t in collect_text_fields(v)]
    if isinstance(obj, (list, tuple)):
        return [t for item in obj for t in collect_text_fields(item)]
    return [obj] if isinstance(obj, str) else []


def check_text_grounding(
    texts: Sequence[str],
    allowed: set[float],
    *,
    extra_domain_constants: Sequence[float] = (0.0, 1.0, 24.0, 48.0, 72.0, 100.0),
) -> GroundingReport:
    """Validate that every quantitative number in `texts` is grounded in `allowed` with correct sign."""
    bank = set(allowed) | {float(c) for c in extra_domain_constants}
    ungrounded: list[str] = []
    sign_bad: list[str] = []
    checked = 0

    for raw_text in texts:
        if not raw_text:
            continue
        scrubbed = _scrub_non_quantities(raw_text)
        for m in _NUM_TOKEN_RE.finditer(scrubbed):
            sign = m.group(1) or ""
            digits = m.group(2) if m.group(2) is not None else m.group(3)
            if not digits:
                continue
            token_str = f"{sign}{digits}"
            val = float(digits.replace(",", ""))
            if sign == "-":
                val = -val
            tail = scrubbed[m.end() : m.end() + 20]
            # Small natural ordinal/cardinal counts (e.g. "2 plants", "3 days", "41 hours")
            # are skipped ONLY when followed by a count noun (never for °C, %, MW, m3/s, EUR!).
            if sign == "" and val == int(val) and 0 <= val <= 12 and _STRUCTURAL_COUNT_WORDS.match(tail):
                continue
            checked += 1
            if _matches(val, bank):
                continue
            # Prose like "lowered by 4.7%" or "down 4.7%" expresses negative value using a word + unsigned magnitude
            head = scrubbed[max(0, m.start() - 28) : m.start()].lower()
            has_neg_word = bool(re.search(r"\b(?:lower(?:ed)?|drop(?:ped)?|fell|cut|reduc(?:ed|tion)|decreas(?:ed)?|down|minus|below|loss|negative)\b", head))
            if sign == "" and has_neg_word and _matches(-val, bank):
                continue
            if sign in ("+", "-") and _matches_magnitude_only(val, bank):
                sign_bad.append(token_str)
            else:
                ungrounded.append(token_str)

    return GroundingReport(
        grounded=(not ungrounded and not sign_bad),
        ungrounded_tokens=ungrounded,
        sign_mismatches=sign_bad,
        checked_count=checked,
    )


def extract_actions_from_text_or_json(prescription_text: str, plant_keys: Sequence[str]) -> dict[str, Any]:
    """Extract structured `prescription` payload from LLM text for `run_deterministic_critic()`.

    Fixes the hollow critic bug in `agent/orchestrator.py` where a hardcoded empty
    `plant_actions: []` was passed into `run_deterministic_critic()`.
    """
    text = (prescription_text or "").strip()
    if text:
        try:
            i, j = text.find("{"), text.rfind("}")
            if i >= 0 and j > i:
                parsed = json.loads(text[i : j + 1])
                if isinstance(parsed, dict) and isinstance(parsed.get("plant_actions"), list):
                    return parsed
        except Exception:
            pass

    lower = text.lower()
    mentions_hitl = bool(
        re.search(
            r"validation\s+humaine|human\s+(?:approval|validation|sign[- ]?off|operator)|en\s+attente|op[ée]rateur\s+humain|hitl",
            lower,
        )
    )
    actions: list[dict[str, Any]] = []
    for pk in plant_keys:
        pk_pat = r"[\s_\-]+".join(re.escape(part) for part in pk.split("_"))
        if not re.search(pk_pat, lower):
            continue
        # Detect explicit power setpoint percentages mentioned near plant key
        pct_match = re.search(rf"(?:{pk_pat})[^.\n]{{0,100}}?(\d{{1,3}}(?:\.\d+)?)\s*%", lower)
        rec_pct = float(pct_match.group(1)) if pct_match else None
        wants_derog = bool(
            re.search(rf"(?:{pk_pat})[^.\n]{{0,120}}?(?:d[ée]rogation|cce\b|request_asn_derogation)", lower)
        )
        wants_cut = bool(
            re.search(rf"(?:{pk_pat})[^.\n]{{0,100}}?(?:baisse|r[ée]dui|modulation|curtail|arr[êe]t|shut\s*down)", lower)
        )
        if wants_derog:
            act_name = "REQUEST_ASN_DEROGATION"
        elif wants_cut or (rec_pct is not None and rec_pct < 99.0):
            act_name = "SCHEDULE_DAY_AHEAD_MODULATION"
        else:
            act_name = "HOLD"

        q50_match = re.search(r"q50[^.\n]{0,40}?(\d{1,3}(?:\.\d+)?)\s*%", lower)
        q50_pct = float(q50_match.group(1)) if q50_match else (100.0 if act_name == "HOLD" else None)
        has_umm = bool(re.search(r"\b(?:remit|umm)\b", lower))
        entry: dict[str, Any] = {
            "plant_key": pk,
            "action": act_name,
            "recommended_power_pct": rec_pct if rec_pct is not None else 100.0,
            "median_alternative_pct": q50_pct,
            "asn_derogation_prep": wants_derog,
        }
        if has_umm:
            entry["remit_umm_draft"] = "referenced_in_prescription"
        actions.append(entry)

    return {
        "requires_human_approval": mentions_hitl,
        "plant_actions": actions,
        "extracted_from_free_text": True,
    }
