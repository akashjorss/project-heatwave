"""Reproduce the July 14, 2022 Timestral-209M demand failure-mode figure from CSV.

Usage:
    python3 scripts/plot_july14_failure_mode.py
"""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
CSV_PATH = ROOT / "docs" / "assets" / "july14_demand_failure_mode.csv"
OUT_PNG = ROOT / "docs" / "assets" / "july14_demand_failure_mode.png"


def main() -> None:
    dts_all: list[datetime] = []
    act_all: list[float] = []
    by_day: dict[str, dict[str, list]] = {}

    with CSV_PATH.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            dt = datetime.fromisoformat(row["timestamp_utc"].replace("Z", ""))
            act_gw = float(row["demand_actual_mw"]) / 1000.0
            dts_all.append(dt)
            act_all.append(act_gw)

            if row["timestral_209m_q50_mw"]:
                dk = row["date"]
                bucket = by_day.setdefault(dk, {"dts": [], "q10": [], "q50": [], "q90": [], "j7": []})
                bucket["dts"].append(dt)
                bucket["q10"].append(float(row["timestral_209m_q10_mw"]) / 1000.0)
                bucket["q50"].append(float(row["timestral_209m_q50_mw"]) / 1000.0)
                bucket["q90"].append(float(row["timestral_209m_q90_mw"]) / 1000.0)
                bucket["j7"].append(float(row["baseline_j7_mw"]) / 1000.0)

    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"],
            "axes.edgecolor": "#d1d5db",
            "axes.linewidth": 0.8,
        }
    )

    fig, ax = plt.subplots(figsize=(11.5, 5.2), dpi=240)
    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#ffffff")

    ax.axvspan(datetime(2022, 7, 14, 0, 0), datetime(2022, 7, 15, 0, 0), color="#f3f4f6", zorder=0)
    for day in (13, 14, 15):
        ax.axvline(datetime(2022, 7, day, 0, 0), color="#e5e7eb", linewidth=0.9, zorder=1)
    ax.grid(True, which="major", axis="y", color="#f0f1f3", linewidth=0.9, zorder=0)
    ax.set_axisbelow(True)

    for idx_d, dk in enumerate(("2022-07-13", "2022-07-14", "2022-07-15")):
        d = by_day[dk]
        ax.fill_between(
            d["dts"], d["q10"], d["q90"], color="#f97316", alpha=0.20, linewidth=0,
            label="Timestral-209M [q10, q90]" if idx_d == 0 else None, zorder=2,
        )
        ax.plot(
            d["dts"], d["q50"], color="#ea580c", linewidth=1.9, linestyle="--",
            label="Timestral-209M q50 (prévision 24h)" if idx_d == 0 else None, zorder=4,
        )
        if dk == "2022-07-14":
            ax.plot(d["dts"], d["j7"], color="#9ca3af", linewidth=1.1, linestyle=":", label="Baseline J-7 (7 juil.)", zorder=3)

    ax.plot(dts_all, act_all, color="#111827", linewidth=2.1, label="Demande réelle RTE (eCO2mix)", zorder=5)

    t_miss = datetime(2022, 7, 14, 6, 0)
    y_act, y_q50 = 38.982, 48.279
    ax.plot([t_miss, t_miss], [y_act, y_q50], color="#b91c1c", linewidth=1.4, zorder=6)
    ax.scatter([t_miss, t_miss], [y_act, y_q50], color=["#111827", "#ea580c"], edgecolor="#ffffff", s=36, linewidth=1.0, zorder=7)
    ax.annotate(
        "+9,3 GW\n(14 juil. 06h UTC)",
        xy=(t_miss, 43.6),
        xytext=(datetime(2022, 7, 14, 8, 30), 40.6),
        fontsize=9.0, color="#991b1b", fontweight="semibold",
        arrowprops=dict(arrowstyle="-", color="#b91c1c", lw=0.9),
        va="center", ha="left", zorder=8,
    )

    ax.text(datetime(2022, 7, 12, 12, 0), 58.6, "12 juil. · observé", ha="center", va="top", fontsize=8.8, color="#6b7280")
    ax.text(datetime(2022, 7, 13, 12, 0), 58.6, "13 juil. · MAE 0,4 GW", ha="center", va="top", fontsize=8.8, color="#374151")
    ax.text(datetime(2022, 7, 14, 12, 0), 58.6, "14 juil. (férié) · MAE 5,7 GW", ha="center", va="top", fontsize=8.8, color="#991b1b", fontweight="semibold")
    ax.text(datetime(2022, 7, 15, 12, 0), 58.6, "15 juil. · MAE 0,6 GW", ha="center", va="top", fontsize=8.8, color="#374151")

    ax.set_ylim(33, 60)
    ax.set_xlim(datetime(2022, 7, 12, 0, 0), datetime(2022, 7, 15, 23, 0))
    ax.set_ylabel("Demande électrique France (GW)", color="#374151", fontsize=10, labelpad=8)
    ax.tick_params(colors="#4b5563", labelsize=9, length=3)
    ax.xaxis.set_major_locator(mdates.HourLocator(byhour=[0, 12]))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d juil.\n%Hh"))
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)

    fig.text(0.07, 0.94, "Demande électrique française autour du 14 juillet 2022 : réel vs Timestral-209M",
             color="#111827", fontsize=13, fontweight="bold")
    fig.text(0.07, 0.895, "Prévisions causales à 24h (contexte 336h, covariables heure + week-end) — surestimation systématique le jour férié",
             color="#6b7280", fontsize=9.3)

    ax.legend(loc="upper left", bbox_to_anchor=(0.0, 1.115), frameon=False, ncol=4,
              fontsize=8.8, handlelength=2.2, columnspacing=1.5, labelcolor="#374151")

    plt.subplots_adjust(left=0.07, right=0.98, top=0.80, bottom=0.12)
    plt.savefig(OUT_PNG, dpi=240, facecolor="#ffffff")
    print(f"Saved -> {OUT_PNG}")


if __name__ == "__main__":
    main()
