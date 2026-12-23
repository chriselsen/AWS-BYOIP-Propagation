#!/usr/bin/env python3
"""
Draw the hourly propagation graph from data/propagation.csv.

  python scripts/graph.py --days 7                 # one point per event
  python scripts/graph.py --daily --days 30        # one point per UTC day
  python scripts/graph.py --demo --out /tmp/mockup.png   # synthetic data, for layout checks only
"""
import argparse
import csv
import math
import random
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.ticker as mticker  # noqa: E402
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


ANOMALY_COLOR = "#c0392b"
ANOMALY_LABELS = {
    "announced-before-t0": "route already announced before the API call (not measured)",
    "withdrawn-before-t0": "route already withdrawn before the API call (not measured)",
    "partly-announced-before-t0": "many peers had the route before the API call (left out)",
    "partly-withdrawn-before-t0": "many peers had withdrawn before the API call (left out)",
}


def read_anomalies(path):
    """Events whose change was already visible before the AWS API call, see scripts/collect.py."""
    path = Path(path)
    if not path.exists():
        return []
    with open(path, newline="") as f:
        return sorted(({
            "time": datetime.strptime(r["event_time"], TIME_FMT).replace(tzinfo=timezone.utc),
            "action": r["action"], "kind": r["kind"], "peers": int(r["peers"]),
            "first": float(r["first"]), "median": float(r["median"]), "last": float(r["last"]),
        } for r in csv.DictReader(f)), key=lambda a: a["time"])


def demo_anomalies(days):
    t = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(days=min(days, 3))
    t = t.replace(hour=22)
    return [{"time": t, "action": "advertise", "kind": "announced-before-t0", "peers": 330, "first": -132.0, "median": -131.0, "last": -25.0}]


def mark_anomalies(ax, anomalies, action):
    """A dotted line and a marker at the bottom of the panel for each event that could not be measured (or only partly)."""
    mine = [a for a in anomalies if a["action"] == action]
    labelled = set()
    for a in mine:
        label = None if a["kind"] in labelled else ANOMALY_LABELS.get(a["kind"], a["kind"])   # one legend entry per kind
        labelled.add(a["kind"])
        ax.axvline(a["time"], color=ANOMALY_COLOR, ls=":", lw=1.2, zorder=1)
        ax.plot([a["time"]], [0.05], ls="none", marker="X", ms=8, color=ANOMALY_COLOR, zorder=5,
                transform=ax.get_xaxis_transform(), clip_on=False, label=label)
    return bool(mine)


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


LOG_TICKS = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000]


def clip_for_log(values):
    """Values for a logarithmic axis: at least 1 second (the data has a resolution of 1 second), NaN stays NaN."""
    return [v if v != v else max(v, 1.0) for v in values]


def set_log_axis(ax, values):
    """Logarithmic seconds axis with plain numbers as ticks (1, 2, 5, 10, 20, ...), limits just outside the data.
    A single very slow event no longer flattens all the others."""
    vals = [v for v in values if v == v]
    lo = max([t for t in LOG_TICKS if vals and t <= min(vals) * 0.9] or [1])
    hi = min([t for t in LOG_TICKS if vals and t >= max(vals) * 1.6] or [100 if not vals else LOG_TICKS[-1]])   # headroom for the legend
    if hi <= lo:
        hi = lo * 10
    ax.set_yscale("log")
    ax.set_ylim(lo, hi)
    ax.yaxis.set_major_locator(mticker.FixedLocator([t for t in LOG_TICKS if lo <= t <= hi]))
    ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g}"))
    ax.yaxis.set_minor_locator(mticker.NullLocator())
    ax.set_ylabel("seconds (logarithmic scale)")
    ax.grid(axis="y", color="#dddddd")


def draw_peers(ax, rows):
    """Peers behind each event as lines. The axis is zoomed to the data, otherwise 332 or 336 peers look the same."""
    for action in ("advertise", "withdraw"):
        sel = [r for r in rows if r["action"] == action]
        if sel:
            ax.plot([r["time"] for r in sel], [r["peers"] for r in sel], color=COLORS[action], lw=1, marker="o", ms=3, label=action)
    peers = [r["peers"] for r in rows]
    if peers:
        lo, hi = min(peers), max(peers)
        pad = max(2, (hi - lo) * 0.25)
        ax.set_ylim(lo - pad, hi + pad)
        ax.yaxis.set_major_locator(mticker.MaxNLocator(nbins=4, integer=True))
        ax.legend(loc="lower right", fontsize=8, ncol=2, frameon=False)
    ax.set_ylabel("RIS peers")
    ax.grid(axis="y", color="#dddddd")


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


def draw(rows, days, out, demo=False, anomalies=()):
    fig, axes = plt.subplots(3, 1, figsize=(12, 9), sharex=True,
                             gridspec_kw={"height_ratios": [3, 3, 1.1], "hspace": 0.25})
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)

    for ax, action in zip(axes[:2], ("advertise", "withdraw")):
        xs, c = series(rows, action)
        color = COLORS[action]
        if xs:
            lo, med, hi = clip_for_log(c["p5"]), clip_for_log(c["median"]), clip_for_log(c["p95"])
            ax.fill_between(xs, lo, hi, color=color, alpha=0.2, label="5th to 95th percentile of RIS peers")
            ax.plot(xs, med, color=color, lw=1.6, marker="o", ms=3, label="median")
            set_log_axis(ax, lo + med + hi)
        else:
            ax.text(0.5, 0.5, "No data yet", transform=ax.transAxes, ha="center", va="center", color="#7f7f7f")
            set_log_axis(ax, [])
        mark_anomalies(ax, anomalies, action)
        if ax.get_legend_handles_labels()[0]:
            ax.legend(loc="upper right", fontsize=8, ncol=2, frameon=False)
        ax.set_title(TITLES[action], fontsize=10, loc="left")

    ax = axes[2]
    draw_peers(ax, rows)
    ax.set_title("Number of RIS peers that contributed to each event (the axis does not start at 0)", fontsize=10, loc="left")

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
    return fig


def daily_stats(rows, action):
    """One entry per UTC day with events of this action: the median of the event medians, the fastest
    and slowest event median, the highest 95th percentile of any event, and the number of events."""
    by_day = {}
    for r in rows:
        if r["action"] == action:
            by_day.setdefault(r["time"].date(), []).append(r)
    stats = []
    for day in sorted(by_day):
        ev = by_day[day]
        medians = [r["median"] for r in ev]
        stats.append({
            "day": day, "events": len(ev), "median": statistics.median(medians),
            "lo": min(medians), "hi": max(medians), "p95": max(r["p95"] for r in ev),
        })
    return stats


def daily_series(stats):
    """Dates and value lists, with a NaN for every day without events so that lines are not drawn across gaps."""
    xs, cols, prev = [], {k: [] for k in ("median", "lo", "hi", "p95")}, None
    for st in stats:
        while prev is not None and (st["day"] - prev).days > 1:
            prev += timedelta(days=1)
            xs.append(prev)
            for c in cols.values():
                c.append(math.nan)
        xs.append(st["day"])
        for k, c in cols.items():
            c.append(st[k])
        prev = st["day"]
    return xs, cols


def draw_daily(rows, days, out, demo=False, anomalies=()):
    fig, axes = plt.subplots(3, 1, figsize=(12, 9), sharex=True,
                             gridspec_kw={"height_ratios": [3, 3, 1.1], "hspace": 0.25})
    end = datetime.now(timezone.utc)
    first_day = (end - timedelta(days=days)).date()
    rows = [r for r in rows if r["time"].date() >= first_day]
    daily_titles = {
        "advertise": "Advertise: seconds until a RIS peer has the route, one point per UTC day",
        "withdraw": "Withdraw: seconds until a RIS peer has dropped the route, one point per UTC day",
    }
    for ax, action in zip(axes[:2], ("advertise", "withdraw")):
        stats = daily_stats(rows, action)
        xs, c = daily_series(stats)
        color = COLORS[action]
        if xs:
            lo, med, hi, p95 = (clip_for_log(c[k]) for k in ("lo", "median", "hi", "p95"))
            ax.fill_between(xs, lo, hi, color=color, alpha=0.2, label="fastest to slowest event median of the day")
            ax.plot(xs, med, color=color, lw=1.6, marker="o", ms=4, label="median of the event medians")
            ax.plot(xs, p95, color=color, lw=1, ls="--", label="highest 95th percentile of any event")
            ax.legend(loc="upper left", fontsize=8, ncol=1, frameon=False)
            set_log_axis(ax, lo + med + hi + p95)
        else:
            ax.text(0.5, 0.5, "No data yet", transform=ax.transAxes, ha="center", va="center", color="#7f7f7f")
            set_log_axis(ax, [])
        ax.set_title(daily_titles[action], fontsize=10, loc="left")

    ax = axes[2]
    for action, offset in (("advertise", -0.2), ("withdraw", 0.2)):
        st = daily_stats(rows, action)
        day_x = lambda d: mdates.date2num(datetime.combine(d, datetime.min.time())) + offset
        ax.bar([day_x(x["day"]) for x in st], [x["events"] for x in st], width=0.4, color=COLORS[action])
        # events that could not be measured stand on top of the measured ones, hatched (partly measured events are counted already)
        counts = {}
        for a in anomalies:
            if a["action"] == action and a["time"].date() >= first_day and not a["kind"].startswith("partly-"):
                counts[a["time"].date()] = counts.get(a["time"].date(), 0) + 1
        measured = {x["day"]: x["events"] for x in st}
        ax.bar([day_x(d) for d in counts], list(counts.values()), bottom=[measured.get(d, 0) for d in counts],
               width=0.4, fill=False, edgecolor=COLORS[action], hatch="////", linewidth=1)
    ax.set_ylabel("events")
    ax.set_ylim(0, 13.5)
    ax.set_title("Events per day (12 per action when complete, the first and the current day are partial, hatched: not measured)", fontsize=10, loc="left")
    ax.grid(axis="y", color="#dddddd")

    axes[2].set_xlim(datetime.combine(first_day, datetime.min.time()) - timedelta(days=0.6), end.replace(tzinfo=None) + timedelta(days=0.6))
    axes[2].xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=12))
    axes[2].xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
    axes[2].set_xlabel("Day (UTC)")

    title = f"AWS BYOIP propagation times, daily summary of the last {days} days"
    if demo:
        title += "   [MOCKUP: synthetic data]"
    fig.suptitle(title, fontsize=14, y=0.97)
    fig.text(0.99, 0.005, f"Generated {end:%Y-%m-%d %H:%M} UTC", ha="right", fontsize=7, color="#7f7f7f")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=130, bbox_inches="tight")
    return fig


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=None, help="days to show (default 7, or 30 with --daily)")
    p.add_argument("--daily", action="store_true", help="one point per UTC day instead of one per event")
    p.add_argument("--csv", default=ROOT / "data" / "propagation.csv")
    p.add_argument("--out", default=None, help="default docs/hourly-propagation.png, or docs/daily-propagation.png with --daily")
    p.add_argument("--anomalies", default=ROOT / "data" / "anomalies.csv", help="events that were already visible before the API call")
    p.add_argument("--demo", action="store_true", help="use synthetic data (mockup)")
    a = p.parse_args()
    days = a.days if a.days is not None else (30 if a.daily else 7)
    if days < 1:
        p.error("--days must be >= 1")
    out = a.out or ROOT / "docs" / ("daily-propagation.png" if a.daily else "hourly-propagation.png")

    rows = demo_rows(days) if a.demo else read_rows(a.csv)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    anomalies = demo_anomalies(days) if a.demo else read_anomalies(a.anomalies)
    anomalies = [x for x in anomalies if x["time"] >= cutoff]
    if a.daily:
        draw_daily(rows, days, out, demo=a.demo, anomalies=anomalies)
    else:
        draw([r for r in rows if r["time"] >= cutoff], days, out, demo=a.demo, anomalies=anomalies)


if __name__ == "__main__":
    main()
