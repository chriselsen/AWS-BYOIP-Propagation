#!/usr/bin/env python3
"""
Draw the hourly propagation graph from data/propagation.csv.

  python scripts/graph.py --days 7
  python scripts/graph.py --demo --out /tmp/mockup.png   # synthetic data, for layout checks only
"""
import argparse
import csv
import math
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TIME_FMT = "%Y-%m-%dT%H:%M:%SZ"
COLORS = {"advertise": "#4472C4", "withdraw": "#ED7D31"}
TITLES = {
    "advertise": "Advertise (even UTC hours): seconds from AdvertiseByoipCidr until a RIS peer has the route",
    "withdraw": "Withdraw (odd UTC hours): seconds from WithdrawByoipCidr until a RIS peer has dropped the route",
}


def read_rows(path):
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            rows.append({
                "time": datetime.strptime(r["event_time"], TIME_FMT).replace(tzinfo=timezone.utc),
                "action": r["action"],
                "peers": int(r["peers"]),
                **{k: float(r[k]) for k in ("min", "p5", "median", "p95", "max")},
            })
    return sorted(rows, key=lambda r: r["time"])


def demo_rows(days):
    """Synthetic data that only imitates the expected shape. Values are invented, only the layout is meant to be representative. Never commit this as real output."""
    rnd = random.Random(7)
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    rows = []
    for h in range(days * 24, 0, -1):
        t = now - timedelta(hours=h)
        if 30 <= h < 34:  # simulated collection gap
            continue
        action = "advertise" if t.hour % 2 == 0 else "withdraw"
        if action == "advertise":
            med = rnd.gauss(30, 6)
            row = {"min": med - 12, "p5": med - 8, "median": med,
                   "p95": med + rnd.uniform(20, 40), "max": med + rnd.uniform(150, 450)}
        else:
            med = rnd.gauss(190, 25)
            row = {"min": med - 100, "p5": med - 75, "median": med,
                   "p95": med + rnd.uniform(80, 130), "max": med + rnd.uniform(500, 900)}
        row.update(time=t, action=action, peers=int(rnd.gauss(335, 4)))
        rows.append(row)
    return rows


def series(rows, action, max_gap=timedelta(hours=3)):
    """X values and column lists; a NaN is inserted at collection gaps so lines are not drawn across them."""
    xs, cols, prev = [], {k: [] for k in ("p5", "median", "p95")}, None
    for r in rows:
        if r["action"] != action:
            continue
        if prev is not None and r["time"] - prev > max_gap:
            xs.append(prev + timedelta(hours=1))
            for c in cols.values():
                c.append(math.nan)
        xs.append(r["time"])
        for k, c in cols.items():
            c.append(r[k])
        prev = r["time"]
    return xs, cols


def draw(rows, days, out, demo=False):
    fig, axes = plt.subplots(3, 1, figsize=(12, 9), sharex=True,
                             gridspec_kw={"height_ratios": [3, 3, 1.1], "hspace": 0.25})
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)

    for ax, action in zip(axes[:2], ("advertise", "withdraw")):
        xs, c = series(rows, action)
        color = COLORS[action]
        if xs:
            ax.fill_between(xs, c["p5"], c["p95"], color=color, alpha=0.2, label="5th to 95th percentile of RIS peers")
            ax.plot(xs, c["median"], color=color, lw=1.6, marker="o", ms=3, label="median")
            ax.legend(loc="upper right", fontsize=8, ncol=2, frameon=False)
        else:
            ax.text(0.5, 0.5, "No data yet", transform=ax.transAxes, ha="center", va="center", color="#7f7f7f")
        ax.set_title(TITLES[action], fontsize=10, loc="left")
        ax.set_ylabel("seconds")
        ax.set_ylim(bottom=0, top=(ax.get_ylim()[1] * 1.15) if xs else 1)
        ax.grid(axis="y", color="#dddddd")

    ax = axes[2]
    for action, offset in (("advertise", -0.2), ("withdraw", 0.2)):
        sel = [r for r in rows if r["action"] == action]
        ax.bar([mdates.date2num(r["time"]) + offset / 24 for r in sel], [r["peers"] for r in sel],
               width=0.35 / 24, color=COLORS[action])
    ax.set_ylabel("RIS peers")
    ax.set_title("Number of RIS peers that contributed to each event", fontsize=10, loc="left")
    ax.grid(axis="y", color="#dddddd")

    axes[2].set_xlim(start, end)
    axes[2].xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=10))
    axes[2].xaxis.set_major_formatter(mdates.DateFormatter("%m-%d\n%H:%M"))
    axes[2].set_xlabel("Event time (UTC)")

    title = f"AWS BYOIP propagation times, last {days} days"
    if demo:
        title += "   [MOCKUP: synthetic data]"
    fig.suptitle(title, fontsize=14, y=0.97)
    fig.text(0.99, 0.005, f"Generated {end:%Y-%m-%d %H:%M} UTC", ha="right", fontsize=7, color="#7f7f7f")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=130, bbox_inches="tight")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--csv", default=ROOT / "data" / "propagation.csv")
    p.add_argument("--out", default=ROOT / "docs" / "hourly-propagation.png")
    p.add_argument("--demo", action="store_true", help="use synthetic data (mockup)")
    a = p.parse_args()
    if a.days < 1:
        p.error("--days must be >= 1")

    rows = demo_rows(a.days) if a.demo else read_rows(a.csv)
    cutoff = datetime.now(timezone.utc) - timedelta(days=a.days)
    draw([r for r in rows if r["time"] >= cutoff], a.days, a.out, demo=a.demo)


if __name__ == "__main__":
    main()
