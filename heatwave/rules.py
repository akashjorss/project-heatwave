"""Deterministic ASN/EDF regulatory, PWR commitment, REMIT, EPEX gate, and Critic rule engine.

Backed by the official 51-rule EDF thermal discharge dataset and 57-unit nuclear fleet catalog
(`heatwave/edf_catalog_snapshot.json`), so every legal threshold, seasonal switch, upstream
condition, unit minimum design power, EPEX J-1 12:00 Paris gate, and HITL guardrail is evaluated
deterministically without LLM hallucination.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

PARIS_TZ = ZoneInfo("Europe/Paris")
SNAPSHOT_PATH = Path(__file__).resolve().parent / "edf_catalog_snapshot.json"

PLANT_KEY_TO_EDF_CENTRALE: dict[str, str] = {
    "belleville": "BELLEVILLE",
    "blayais": "BLAYAIS (LE)",
    "bugey": "BUGEY (LE)",
    "cattenom": "CATTENOM",
    "chinon": "CHINON B",
    "chooz": "CHOOZ B",
    "civaux": "CIVAUX",
    "cruas": "CRUAS",
    "dampierre": "DAMPIERRE-EN-BURLY",
    "flamanville": "FLAMANVILLE",
    "golfech": "GOLFECH",
    "gravelines": "GRAVELINES",
    "nogent": "NOGENT-SUR-SEINE",
    "paluel": "PALUEL",
    "penly": "PENLY",
    "saint_alban": "ST-ALBAN-ST-MAURICE",
    "saint_laurent": "ST-LAURENT-DES-EAUX B",
    "tricastin": "TRICASTIN (LE)",
}

EDF_CENTRALE_TO_PLANT_KEY: dict[str, str] = {v: k for k, v in PLANT_KEY_TO_EDF_CENTRALE.items()}

_FRENCH_MONTHS: dict[str, int] = {
    "janvier": 1,
    "fevrier": 2,
    "février": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "aout": 8,
    "août": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "decembre": 12,
    "décembre": 12,
}


@dataclass(frozen=True)
class Bound:
    """Upper/lower numeric bound parsed from an official EDF regulatory expression."""

    op: str  # "<" | "<=" | ">" | ">=" | "range"
    value: float
    lower: float | None = None
    lower_inclusive: bool = False
    upper_inclusive: bool = True

    def matches(self, x: float) -> bool:
        """True if `x` satisfies this condition/limit."""
        if self.op == "<":
            return x < self.value
        if self.op == "<=":
            return x <= self.value
        if self.op == ">":
            return x > self.value
        if self.op == ">=":
            return x >= self.value
        if self.op == "range" and self.lower is not None:
            ok_lo = x >= self.lower if self.lower_inclusive else x > self.lower
            ok_hi = x <= self.value if self.upper_inclusive else x < self.value
            return ok_lo and ok_hi
        return True

    def is_breached(self, x: float) -> bool:
        """True if `x` violates this upper limit (respecting strict `<` vs inclusive `<=`)."""
        return not self.matches(x)

    def to_dict(self) -> dict[str, Any]:
        return {"op": self.op, "value": self.value, "lower": self.lower}


@dataclass(frozen=True)
class UnitSpec:
    centrale: str
    plant_key: str
    unit_name: str
    reactor_type: str
    installed_mw: float
    min_design_mw: float
    max_secondary_reserve_mw: float


@dataclass(frozen=True)
class ThermalRule:
    centrale: str
    plant_key: str
    river: str
    tranche: str | None
    period_start_md: tuple[int, int] | None
    period_end_md: tuple[int, int] | None
    special_conditions: str | None
    is_cce: bool
    t_amont_cond: Bound | None
    q_fleuve_cond: Bound | None
    max_t_down: Bound | None
    max_t_down_stat: str  # "moyen" | "max"
    max_t_discharge: Bound | None
    max_delta_t: Bound | None
    max_delta_t_stat: str  # "moyen" | "max"
    zero_discharge: bool = False
    raw_t_down: str | None = None
    raw_delta_t: str | None = None

    @property
    def stat_mode(self) -> str:
        return "max" if (self.max_t_down_stat == "max" or self.max_delta_t_stat == "max") else "moyen"

    def applies_to_date(self, d: date) -> bool:
        if self.period_start_md is None or self.period_end_md is None:
            return True
        md = (d.month, d.day)
        if self.period_start_md <= self.period_end_md:
            return self.period_start_md <= md <= self.period_end_md
        # Wrap-around winter period (e.g., 1er octobre -> 31 mai)
        return md >= self.period_start_md or md <= self.period_end_md

    def to_dict(self) -> dict[str, Any]:
        return {
            "centrale": self.centrale,
            "plant_key": self.plant_key,
            "river": self.river,
            "tranche": self.tranche,
            "special_conditions": self.special_conditions,
            "is_cce": self.is_cce,
            "max_t_down": self.max_t_down.to_dict() if self.max_t_down else None,
            "max_delta_t": self.max_delta_t.to_dict() if self.max_delta_t else None,
            "max_t_discharge": self.max_t_discharge.to_dict() if self.max_t_discharge else None,
            "stat_mode": self.stat_mode,
            "zero_discharge": self.zero_discharge,
            "raw_t_down": self.raw_t_down,
            "raw_delta_t": self.raw_delta_t,
        }


@dataclass(frozen=True)
class ResolvedPlantRules:
    plant_key: str
    centrale: str
    legal_ref: str
    normal: ThermalRule
    cce: ThermalRule | None

    @property
    def stat_mode(self) -> str:
        return self.normal.stat_mode

    @property
    def effective_cce_max_delta_t(self) -> Bound | None:
        if self.cce is None:
            return None
        return self.cce.max_delta_t if self.cce.max_delta_t is not None else self.normal.max_delta_t

    def to_dict(self) -> dict[str, Any]:
        return {
            "plant_key": self.plant_key,
            "centrale": self.centrale,
            "legal_ref": self.legal_ref,
            "stat_mode": self.stat_mode,
            "normal": self.normal.to_dict(),
            "cce": self.cce.to_dict() if self.cce else None,
        }


@dataclass
class DeterministicCriticResult:
    passed: bool
    blocking_issues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks_run: list[str] = field(default_factory=list)
    asn_physics_compliance: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_french_md(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    s = raw.strip().lower().replace("1er", "1")
    m = re.match(r"^(\d{1,2})\s+([a-zàâçéèêëîïôûùüÿñæœ]+)$", s)
    if not m:
        return None
    day = int(m.group(1))
    month = _FRENCH_MONTHS.get(m.group(2))
    return (month, day) if month else None


def parse_edf_bound(raw: str | None) -> tuple[Bound | None, bool]:
    """Parse an EDF threshold string into `(Bound | None, zero_discharge)`."""
    if not raw:
        return None, False
    s = raw.strip()
    low = s.lower()
    if "aucun rejet" in low:
        return Bound("<=", 0.0), True
    if "t aval" in low and "t amont" in low:
        return Bound("<=", 0.0), False

    norm = s.replace(",", ".").replace("≤", "<=").replace("≥", ">=")
    # Range form: e.g. "28 < T amont <= 30" or "14 < Delta T <= 21"
    m_range = re.match(r"^(-?\d+(?:\.\d+)?)\s*(<=|<)\s*.+?\s*(<=|<)\s*(-?\d+(?:\.\d+)?)$", norm)
    if m_range:
        lo, op_lo, op_hi, hi = m_range.groups()
        return (
            Bound(
                op="range",
                value=float(hi),
                lower=float(lo),
                lower_inclusive=(op_lo == "<="),
                upper_inclusive=(op_hi == "<="),
            ),
            False,
        )

    m_simple = re.match(r"^(<=|<|>=|>)?\s*(-?\d+(?:\.\d+)?)$", norm)
    if m_simple:
        op, val = m_simple.groups()
        return Bound(op=op or "<=", value=float(val)), False

    return None, False


def _is_cce_condition(cond: str | None) -> bool:
    if not cond:
        return False
    low = cond.lower()
    return any(
        tok in low
        for tok in (
            "conditions climatiques exceptionnelles",
            "situations exceptionnelles",
            "situations particulières",
            "indisponibilité fortuite",
        )
    )


@lru_cache(maxsize=1)
def load_edf_catalog() -> dict[str, Any]:
    """Load the bundled official 51-rule + 57-unit EDF snapshot."""
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def load_all_thermal_rules() -> tuple[ThermalRule, ...]:
    catalog = load_edf_catalog()
    parsed: list[ThermalRule] = []
    for row in catalog["thermal_rules"]:
        centrale = str(row.get("centrale", "")).strip()
        pk = EDF_CENTRALE_TO_PLANT_KEY.get(centrale, centrale.lower())
        cond = row.get("conditions_particulieres")
        t_am, _ = parse_edf_bound(row.get("t_amont_c_temperature_du_fleuve_mesuree_a_la_station_amont"))
        q_fl, _ = parse_edf_bound(row.get("q_fleuve_m3s_debit_moyen_journalier_mesure_du_fleuve"))
        raw_t_av = row.get("t_aval_c_temperature_du_fleuve_mesuree_a_la_station_aval")
        t_av, zd1 = parse_edf_bound(raw_t_av)
        t_rej, _ = parse_edf_bound(row.get("t_rejet_c_temperature_du_rejet_mesuree_a_la_station_rejets"))
        raw_dt = row.get("difference_de_temperature_autorisee_c_echauffement_journalier_du_fleuve_autorise")
        dt_b, zd2 = parse_edf_bound(raw_dt)
        # "T aval <= T amont" at Civaux is encoded on t_aval; treat as no absolute cap, dT <= 0
        if raw_t_av and "t amont" in raw_t_av.lower():
            t_av = None
        parsed.append(
            ThermalRule(
                centrale=centrale,
                plant_key=pk,
                river=str(row.get("fleuve_riviere", "")),
                tranche=row.get("tranche"),
                period_start_md=_parse_french_md(row.get("debut_de_periode")),
                period_end_md=_parse_french_md(row.get("fin_de_periode")),
                special_conditions=cond,
                is_cce=_is_cce_condition(cond),
                t_amont_cond=t_am,
                q_fleuve_cond=q_fl,
                max_t_down=t_av,
                max_t_down_stat=str(row.get("t_aval_moy_ou_max_temperature_moyenne_ou_maximum") or "moyen"),
                max_t_discharge=t_rej,
                max_delta_t=dt_b,
                max_delta_t_stat=str(row.get("difference_t_moy_ou_max_temperature_moyenne_ou_maximum") or "moyen"),
                zero_discharge=(zd1 or zd2),
                raw_t_down=raw_t_av,
                raw_delta_t=raw_dt,
            )
        )
    return tuple(parsed)


@lru_cache(maxsize=1)
def load_fleet_units() -> dict[str, tuple[UnitSpec, ...]]:
    catalog = load_edf_catalog()
    by_pk: dict[str, list[UnitSpec]] = {}
    for row in catalog["fleet_units"]:
        centrale = str(row.get("centrale", "")).strip()
        pk = EDF_CENTRALE_TO_PLANT_KEY.get(centrale, centrale.lower())
        p_inst = float(row.get("puissance_installee") or 0.0)
        p_min_raw = row.get("puissance_minimum_de_conception")
        p_min = float(p_min_raw) if p_min_raw is not None else round(0.20 * p_inst, 1)
        r_sec = float(row.get("reserve_secondaire_maximale") or 0.0)
        by_pk.setdefault(pk, []).append(
            UnitSpec(
                centrale=centrale,
                plant_key=pk,
                unit_name=str(row.get("tranche", "")).strip(),
                reactor_type=str(row.get("sous_filiere", "")).strip(),
                installed_mw=p_inst,
                min_design_mw=p_min,
                max_secondary_reserve_mw=r_sec,
            )
        )
    return {k: tuple(v) for k, v in by_pk.items()}


def get_legal_citation(plant_key: str) -> str:
    centrale = PLANT_KEY_TO_EDF_CENTRALE.get(plant_key, plant_key.upper())
    return str(load_edf_catalog().get("legal_citations", {}).get(centrale, "Arrêté ASN en vigueur"))


def _to_utc(dt: datetime | str) -> datetime:
    if isinstance(dt, str):
        parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _rule_specificity(rule: ThermalRule) -> int:
    score = 0
    if rule.period_start_md is not None:
        score += 1
    if rule.t_amont_cond is not None:
        score += 2
    if rule.q_fleuve_cond is not None:
        score += 2
    if rule.tranche is not None:
        score += 1
    if rule.special_conditions:
        score += 1
    return score


def resolve_plant_rules(
    plant_key: str,
    dt_utc: datetime | str,
    t_up_c: float | None = None,
    flow_m3s: float | None = None,
    tranche: str | None = None,
    purge_cooler_available: bool = True,
) -> ResolvedPlantRules:
    """Resolve active official NORMAL and CCE thermal rules for a plant at `dt_utc`."""
    if plant_key not in PLANT_KEY_TO_EDF_CENTRALE:
        raise ValueError(f"Unknown plant_key={plant_key!r}; expected one of {sorted(PLANT_KEY_TO_EDF_CENTRALE)}")
    centrale = PLANT_KEY_TO_EDF_CENTRALE[plant_key]
    local_date = _to_utc(dt_utc).astimezone(PARIS_TZ).date()
    candidates = [r for r in load_all_thermal_rules() if r.plant_key == plant_key]
    if tranche:
        tr_matches = [r for r in candidates if r.tranche is None or tranche.upper() in r.tranche.upper()]
        if tr_matches:
            candidates = tr_matches

    def _matches(rule: ThermalRule) -> bool:
        if not rule.applies_to_date(local_date):
            return False
        if rule.t_amont_cond is not None:
            if t_up_c is None or not rule.t_amont_cond.matches(t_up_c):
                return False
        if rule.q_fleuve_cond is not None:
            if flow_m3s is None or not rule.q_fleuve_cond.matches(flow_m3s):
                return False
        # Civaux purge air-cooler special status matching
        if rule.special_conditions and "aéroréfrigérant de purge" in rule.special_conditions.lower():
            low = rule.special_conditions.lower()
            if "étiage hivernal" in low:
                return False
            if "disponible" in low and "indisponibilité" not in low and not purge_cooler_available:
                return False
            if "indisponibilité" in low and purge_cooler_available and not rule.is_cce:
                return False
        return True

    normal_matches = [r for r in candidates if not r.is_cce and _matches(r)]
    if not normal_matches:
        # Fallback to least-specific date-matching normal rule when optional condition inputs are absent
        normal_matches = [r for r in candidates if not r.is_cce and r.applies_to_date(local_date)]
    if not normal_matches:
        normal_matches = [r for r in candidates if not r.is_cce]
    normal_rule = max(normal_matches, key=_rule_specificity)

    cce_matches = [r for r in candidates if r.is_cce and _matches(r)]
    cce_rule = max(cce_matches, key=_rule_specificity) if cce_matches else None

    return ResolvedPlantRules(
        plant_key=plant_key,
        centrale=centrale,
        legal_ref=get_legal_citation(plant_key),
        normal=normal_rule,
        cce=cce_rule,
    )


# ===== FRENCH PUBLIC HOLIDAYS (FIXED + MOVEABLE EASTER/ASCENSION/WHIT) =====
def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm for Easter Sunday."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def french_holiday_name(d: date) -> str | None:
    """Return French national public holiday name for `d`, or None."""
    fixed = {
        (1, 1): "Jour de l'An",
        (5, 1): "Fête du Travail",
        (5, 8): "Victoire 1945",
        (7, 14): "Fête Nationale (14 Juillet) — chute demande ~8-10 GW",
        (8, 15): "Assomption (15 Août) — baisse demande estivale",
        (11, 1): "Toussaint",
        (11, 11): "Armistice 1918",
        (12, 25): "Noël",
    }
    if (d.month, d.day) in fixed:
        return fixed[(d.month, d.day)]
    easter = _easter_sunday(d.year)
    moveable = {
        easter + timedelta(days=1): "Lundi de Pâques",
        easter + timedelta(days=39): "Ascension",
        easter + timedelta(days=50): "Lundi de Pentecôte",
    }
    return moveable.get(d)


def is_french_holiday(d: date) -> bool:
    return french_holiday_name(d) is not None


# ===== EPEX SPOT FRANCE DAY-AHEAD GATE (12:00 Europe/Paris ON J-1) =====
def is_epex_day_ahead(as_of_utc: datetime | str, delivery_utc: datetime | str) -> bool:
    """True iff `delivery_utc` can still be cleared in EPEX SPOT France Day-Ahead (gate 12:00 Paris J-1)."""
    as_of = _to_utc(as_of_utc)
    delivery = _to_utc(delivery_utc)
    if delivery < as_of + timedelta(hours=1):
        return False
    as_of_paris = as_of.astimezone(PARIS_TZ)
    delivery_paris = delivery.astimezone(PARIS_TZ)
    gate_paris = datetime.combine(
        delivery_paris.date() - timedelta(days=1),
        time(12, 0),
        tzinfo=PARIS_TZ,
    )
    return as_of_paris < gate_paris


# ===== CAUSAL REMIT DEDUPLICATION & AVAILABLE SITE CEILING =====
def deduplicate_remit_notices(
    notices: Sequence[Mapping[str, Any]],
    as_of_utc: datetime | str,
) -> list[dict[str, Any]]:
    """Keep strictly causal (`issued_at <= as_of_utc`), latest-version, Active REMIT notices."""
    as_of = _to_utc(as_of_utc)
    latest_by_id: dict[str, tuple[tuple[int, datetime], dict[str, Any]]] = {}

    for idx, raw in enumerate(notices):
        issued_raw = raw.get("issued_at") or raw.get("issued_at_utc") or raw.get("date_de_publication")
        issued_dt = _to_utc(issued_raw) if issued_raw else None
        if issued_dt is not None and issued_dt > as_of:
            continue  # Strictly causal: ignore notices published after replay time

        remit_id = str(raw.get("remit_id") or raw.get("identifiant") or raw.get("notice_id") or f"row_{idx}")
        version = int(raw.get("version_num") or raw.get("numero_de_version") or 1)
        sort_key = (version, issued_dt or datetime.min.replace(tzinfo=UTC))

        prev = latest_by_id.get(remit_id)
        if prev is None or sort_key >= prev[0]:
            latest_by_id[remit_id] = (sort_key, dict(raw))

    active: list[dict[str, Any]] = []
    for _, notice in latest_by_id.values():
        status = str(notice.get("status") or "Active").strip().lower()
        if status in ("annulée", "annulee", "cancelled", "inactive", "inactif"):
            continue
        end_raw = notice.get("end_at") or notice.get("end_at_utc") or notice.get("date_de_fin")
        if end_raw and _to_utc(end_raw) < as_of:
            continue
        active.append(notice)
    return active


def compute_site_remit_ceiling_mw(
    plant_key: str,
    notices: Sequence[Mapping[str, Any]],
    as_of_utc: datetime | str,
) -> dict[str, Any]:
    """Compute effective available site MW after applying active causal REMIT notices."""
    units = load_fleet_units().get(plant_key, ())
    if not units:
        return {"installed_mw": 0.0, "available_mw": 0.0, "offline_mw": 0.0, "unit_ceilings": {}}

    as_of = _to_utc(as_of_utc)
    active = deduplicate_remit_notices(notices, as_of)
    unit_ceilings = {u.unit_name.upper(): u.installed_mw for u in units}

    for n in active:
        start_raw = n.get("start_at") or n.get("start_at_utc") or n.get("date_de_debut")
        if start_raw and _to_utc(start_raw) > as_of + timedelta(hours=24):
            continue
        u_name = str(n.get("unit_name") or n.get("nom") or "").strip().upper()
        avail = n.get("available_mw")
        if avail is None:
            avail = n.get("puissance_disponible_mw")
        if avail is None and n.get("max_mw") is not None and n.get("lost_mw") is not None:
            avail = max(0.0, float(n["max_mw"]) - float(n["lost_mw"]))
        if avail is None:
            continue
        for known in list(unit_ceilings):
            # Match e.g. "GOLFECH 1" or "ST LAURENT B 1" -> "ST-LAURENT-DES-EAUX B 1"
            k_norm = re.sub(r"[^A-Z0-9]+", " ", known).strip()
            u_norm = re.sub(r"[^A-Z0-9]+", " ", u_name).strip()
            if u_norm and (u_norm == k_norm or k_norm.endswith(u_norm) or u_norm.endswith(k_norm)):
                unit_ceilings[known] = min(unit_ceilings[known], max(0.0, float(avail)))

    installed = sum(u.installed_mw for u in units)
    available = sum(unit_ceilings.values())
    return {
        "installed_mw": round(installed, 1),
        "available_mw": round(available, 1),
        "offline_mw": round(max(0.0, installed - available), 1),
        "unit_ceilings": unit_ceilings,
        "active_notices_count": len(active),
    }


# ===== PWR UNIT COMMITMENT (P_MIN FORBIDDEN ZONES & XENON-135 LOCKOUT) =====
def validate_site_commitment(
    plant_key: str,
    target_mw: float,
    available_site_mw: float | None = None,
) -> dict[str, Any]:
    """Validate whether `target_mw` lies inside a physically legal PWR unit-commitment band."""
    units = load_fleet_units().get(plant_key, ())
    if not units:
        return {
            "is_valid": True,
            "snapped_mw": max(0.0, target_mw),
            "coupled_units": 1 if target_mw > 0 else 0,
            "decoupled_units": 0,
            "triggers_xenon_lockout": False,
        }

    # Determine how many units are currently available on site
    sorted_units = sorted(units, key=lambda u: u.installed_mw)
    total_inst = sum(u.installed_mw for u in sorted_units)
    eff_avail = total_inst if available_site_mw is None else min(total_inst, max(0.0, available_site_mw))

    # Approximate available unit count from eff_avail
    avail_units: list[UnitSpec] = []
    rem = eff_avail
    for u in sorted_units:
        if rem >= u.min_design_mw - 1.0:
            avail_units.append(u)
            rem -= u.installed_mw
    n_avail = len(avail_units)

    if target_mw <= 1e-6:
        return {
            "is_valid": True,
            "snapped_mw": 0.0,
            "coupled_units": 0,
            "decoupled_units": n_avail,
            "triggers_xenon_lockout": n_avail > 0,
        }

    # Build feasible bands [sum(P_min_1..k), min(eff_avail, sum(P_inst_1..k))] for k=1..n_avail
    bands: list[tuple[int, float, float]] = []
    for k in range(1, n_avail + 1):
        lo = sum(u.min_design_mw for u in avail_units[:k])
        hi = min(eff_avail, sum(u.installed_mw for u in avail_units[:k]))
        if lo <= hi + 1e-6:
            bands.append((k, lo, hi))

    # Prefer highest k whose band covers target_mw (avoid unnecessary unit decoupling!)
    for k, lo, hi in reversed(bands):
        if lo - 1e-6 <= target_mw <= hi + 1e-6:
            decoupled = max(0, n_avail - k)
            return {
                "is_valid": True,
                "snapped_mw": round(target_mw, 1),
                "coupled_units": k,
                "decoupled_units": decoupled,
                "triggers_xenon_lockout": decoupled > 0,
            }

    # Forbidden zone (e.g., 0 < target_mw < P_min_1): snap conservatively downward to 0 or nearest valid ceiling
    snapped = 0.0
    coupled = 0
    for k, lo, hi in bands:
        if target_mw > hi:
            snapped = hi
            coupled = k
    decoupled = max(0, n_avail - coupled)
    return {
        "is_valid": False,
        "snapped_mw": round(snapped, 1),
        "coupled_units": coupled,
        "decoupled_units": decoupled,
        "triggers_xenon_lockout": decoupled > 0,
        "min_unit_mw": avail_units[0].min_design_mw if avail_units else 0.0,
    }


def check_maneuver_sobriety(
    existing_exec_hours: Sequence[int],
    new_exec_h: int,
    risk_pct: int,
) -> tuple[bool, str]:
    """Enforce REP maneuver sobriety: >=24h cooldown (>=8h emergency if risk>=75%) & <=2 cycles/24h."""
    if not existing_exec_hours:
        return True, "No prior maneuvers in window."
    min_gap = 8 if risk_pct >= 75 else 24
    nearest = min(abs(new_exec_h - h) for h in existing_exec_hours)
    if nearest < min_gap:
        return False, f"Cooldown violation: {nearest}h since adjacent maneuver (requires >={min_gap}h)."
    in_24h = sum(1 for h in existing_exec_hours if abs(new_exec_h - h) < 24)
    if in_24h >= 2:
        return False, f"Cycle limit exceeded: {in_24h + 1} maneuvers within 24h (max 2/24h)."
    return True, "Maneuver sobriety satisfied."


def check_cce_eligibility(
    has_cce_rule: bool,
    breach_normal_q90: bool,
    breach_cce_q50: bool,
    offline_nuclear_gw: float,
    peak_epex_eur: float,
    reserve_margin_gw: float | None = None,
) -> tuple[bool, str]:
    """Hard deterministic precondition for ASN Art. R.593-40 / CCE derogation preparation."""
    if not has_cce_rule:
        return False, "Plant has no CCE thermal relaxation rule in official EDF/ASN dataset."
    if not breach_normal_q90:
        return False, "Normal ASN limits are not breached at q90; CCE derogation unnecessary."
    if breach_cce_q50:
        return False, "Even CCE limits are breached at q50; physical curtailment is mandatory."
    grid_tight = (
        offline_nuclear_gw >= 20.0
        or peak_epex_eur >= 400.0
        or (reserve_margin_gw is not None and reserve_margin_gw < 4.0)
    )
    if not grid_tight:
        return (
            False,
            f"National grid is relaxed (offline={offline_nuclear_gw:.1f} GW, EPEX={peak_epex_eur:.0f} EUR/MWh); "
            "CCE derogation requires RTE grid-security necessity.",
        )
    return (
        True,
        f"CCE derogation dossier eligible (RTE tension: offline={offline_nuclear_gw:.1f} GW, "
        f"EPEX={peak_epex_eur:.0f} EUR/MWh; requires RTE attestation + enhanced aquatic monitoring).",
    )


def requires_remit_umm(cur_avail_mw: float, target_mw: float, duration_h: int = 1) -> bool:
    """EU Reg. 1227/2011 (REMIT): publish UMM within 1h for capacity reductions >= 100 MW for >= 1h."""
    return (cur_avail_mw - target_mw) >= 100.0 and duration_h >= 1


# ===== HARD DETERMINISTIC CRITIC GATE (R1-R6) =====
def run_deterministic_critic(
    as_of_utc: datetime | str,
    plant_reports: Sequence[Mapping[str, Any]],
    prescription: Mapping[str, Any],
    sensor_lags_h: Mapping[str, float] | None = None,
) -> DeterministicCriticResult:
    """Hard post-LLM safety & regulatory gate run before any prescription reaches HITL."""
    as_of = _to_utc(as_of_utc)
    blocking: list[str] = []
    warnings: list[str] = []
    checks = [
        "causality_guard",
        "hitl_mandatory_gate",
        "pwr_unit_commitment_p_min",
        "asn_cce_eligibility_gate",
        "quantile_q50_q90_presence",
        "remit_100mw_umm_check",
        "french_public_holidays",
        "sensor_freshness_and_proxy_tier",
    ]

    reports_by_key = {str(r["plant_key"]): r for r in plant_reports if "plant_key" in r}
    actions = prescription.get("plant_actions") or []
    has_non_noop = any(str(a.get("action", "HOLD")).upper() not in ("HOLD", "NOMINAL", "NONE") for a in actions)

    # 1. Mandatory HITL gate (Hackathon Rule 5 / R6.4)
    if has_non_noop and prescription.get("requires_human_approval") is not True:
        blocking.append("HITL_VIOLATION: requires_human_approval must be true for any dispatch or derogation action.")

    # 2. Causality check on plant reports
    for pk, rep in reports_by_key.items():
        obs_ts = rep.get("latest_observation_utc")
        if obs_ts and _to_utc(obs_ts) > as_of:
            blocking.append(f"CAUSAL_LEAK({pk}): observation timestamp {obs_ts} exceeds as_of_utc {as_of.isoformat()}.")
        if int(rep.get("tier", 1)) >= 2:
            warnings.append(f"TRIBUTARY_PROXY_WARNING({pk}): Tier-2 tributary proxy station; verify main-stem water temp.")
        spread = rep.get("t_up_spread_q90_q10_c")
        if spread is not None and float(spread) > 2.5:
            warnings.append(f"WIDE_QUANTILE_SPREAD({pk}): T_up q90-q10 spread is {float(spread):.2f} C (>2.5 C).")

    # 3. Sensor freshness warnings
    for label, lag in (sensor_lags_h or {}).items():
        if "flow" in label.lower() and lag > 36.0:
            warnings.append(f"STALE_FLOW({label}): flow observation lags {lag:.1f}h (>36h).")
        elif "temp" in label.lower() and lag > 6.0:
            warnings.append(f"STALE_WATER_TEMP({label}): Hub'Eau temperature lags {lag:.1f}h (>6h OFB lag).")

    # 4. French public holiday window warning (next 48h)
    paris_start = as_of.astimezone(PARIS_TZ).date()
    for d_off in range(3):
        d_chk = paris_start + timedelta(days=d_off)
        h_name = french_holiday_name(d_chk)
        if h_name:
            warnings.append(f"FRENCH_PUBLIC_HOLIDAY({d_chk.isoformat()}): {h_name} — verify demand drop in forecast.")

    # 5. Per-action physical, CCE, quantile, and REMIT checks
    for act in actions:
        pk = str(act.get("plant_key", ""))
        rep = reports_by_key.get(pk, {})
        action_name = str(act.get("action", "HOLD")).upper()

        # Check q50 alternative presence
        if action_name not in ("HOLD", "NOMINAL", "NONE") and act.get("median_alternative_pct") is None:
            blocking.append(f"MISSING_Q50_RANGE({pk}): median_alternative_pct must accompany q90 recommendation.")

        # Check CCE eligibility precondition (R5.2)
        if act.get("asn_derogation_prep") is True and not rep.get("cce_eligible", False):
            blocking.append(
                f"INELIGIBLE_CCE_DEROGATION({pk}): asn_derogation_prep=true rejected "
                f"({rep.get('cce_reason', 'grid/rule precondition not met')})."
            )

        # Check PWR discrete unit-commitment P_min band (R4.1)
        rec_pct = act.get("recommended_power_pct")
        if rec_pct is not None and pk in PLANT_KEY_TO_EDF_CENTRALE:
            avail_mw = float(rep.get("available_mw_after_remit") or rep.get("installed_mw") or 0.0)
            installed_mw = float(rep.get("installed_mw") or avail_mw)
            if installed_mw > 0:
                target_mw = (float(rec_pct) / 100.0) * installed_mw
                comm = validate_site_commitment(pk, target_mw, available_site_mw=avail_mw)
                if not comm["is_valid"]:
                    blocking.append(
                        f"FORBIDDEN_PWR_ZONE({pk}): {rec_pct}% ({target_mw:.0f} MW) violates unit P_min band "
                        f"(nearest safe target: {comm['snapped_mw']:.0f} MW)."
                    )
                if comm["triggers_xenon_lockout"]:
                    warnings.append(
                        f"XENON_135_SHUTDOWN_LOCKOUT({pk}): target decouples {comm['decoupled_units']} unit(s), "
                        "incurring 24-48h Xenon restart lockout."
                    )
                if float(rec_pct) < 85.0:
                    warnings.append(
                        f"BORON_EOC_CHECK({pk}): verify reactor fuel burnup <80% before deep modulation."
                    )
                # Check ACER REMIT >= 100 MW UMM requirement (R3.4)
                if requires_remit_umm(avail_mw, target_mw, duration_h=int(act.get("duration_h", 6))):
                    if not str(act.get("remit_umm_draft") or "").strip():
                        blocking.append(
                            f"MISSING_REMIT_UMM({pk}): curtailment of {avail_mw - target_mw:.0f} MW (>=100 MW) "
                            "requires a draft REMIT UMM notice."
                        )

    # Compute deterministic compliance score in [0.0, 1.0]
    score = max(0.0, round(1.0 - 0.30 * len(blocking), 2))
    return DeterministicCriticResult(
        passed=(len(blocking) == 0),
        blocking_issues=blocking,
        warnings=list(dict.fromkeys(warnings)),
        checks_run=checks,
        asn_physics_compliance=score,
    )
