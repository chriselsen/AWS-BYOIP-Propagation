#!/usr/bin/env python3
"""
Collect hourly BGP propagation times for the AWS BYOIP test prefix.

For every announce/withdraw event written by the Lambda (see backend/), this script
  1. downloads the event file with the exact action timestamp T0,
  2. asks RIPEstat for the RIS BGP updates seen for the prefix around T0,
  3. computes, per RIS peer, how many seconds after T0 the change became visible,
  4. appends one summary row per event to data/propagation.csv.

Events that are already in the CSV are skipped, so the script can be re-run at any time.
With --recompute the CSV is rebuilt from the first event on.
Events whose change was already visible to most peers before the AWS API call (T0) are not measurements:
they are recorded in data/anomalies.csv instead of being retried forever.
RIPEstat publishes RIS data with a delay of several hours, so only events older than
LAG_HOURS are processed. Events for which RIPEstat returns no data yet are retried on the
next run until they fall out of the BACKFILL_DAYS window.

Delay definition per peer (RIPEstat timestamps have 1 second resolution):
  advertise: first announcement (A) for the prefix with origin AS213151 at or after T0.
  withdraw:  last update for the prefix within the window; counted only if it is a
             withdrawal (W). Peers whose last update is still an announcement are
             counted in the "unconverged" column.
The window is 55 minutes after T0. An event is skipped as "incomplete" only if few peers sent
any update at all, a slow event with many unconverged peers is stored with its real numbers.
"""
import csv
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

PREFIX = "2602:fb2a:ff::/48"
ORIGIN_ASN = 213151
EVENT_BASE = os.environ.get("EVENT_BASE", "https://byoip.as213151.net/events/")
EVENT_REGION = os.environ.get("EVENT_REGION", "us-east-1")  # AWS region the Lambda runs in
RIPESTAT_URL = "https://stat.ripe.net/data/bgp-updates/data.json"

LAG_HOURS = 4          # do not process events younger than this (RIPEstat ingestion delay)
MIN_PEER_RATIO = 0.5   # skip an event if fewer peers than this share of the recent median sent any update (partial data)
BACKFILL_DAYS = 14     # how far back to look for events that are not in the CSV yet
FIRST_EVENT = datetime(2026, 12, 14, 5, tzinfo=timezone.utc)  # first hour with an event record, nothing exists before
WINDOW_BEFORE = 60     # seconds before T0 to request from RIPEstat
WINDOW_AFTER = 3300    # seconds after T0 that count towards convergence: withdrawals take minutes, the slowest
                       # ones almost an hour. The next event starts 3600 s after T0, so this is the maximum.

CSV_PATH = Path(__file__).resolve().parent.parent / "data" / "propagation.csv"
FIELDS = ["event_time", "action", "t0", "peers", "unconverged", "min", "p5", "median", "p95", "max"]
# Events whose change was already visible before the AWS API call (no propagation to measure afterwards)
ANOMALIES_PATH = Path(__file__).resolve().parent.parent / "data" / "anomalies.csv"
ANOMALY_FIELDS = ["event_time", "action", "t0", "kind", "peers", "first", "median", "last"]
PRE_WINDOW = 600       # seconds before T0 that are searched for an announcement / withdrawal that came too early
TIME_FMT = "%Y-%m-%dT%H:%M:%SZ"


def percentile(sorted_values, p):
    """Linear-interpolated percentile (p in 0..100) of an already sorted list."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    k = (len(sorted_values) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def http_get(url, params=None, attempts=3, ok_missing=False):
    """GET with retries. Returns the response, or None for a missing object if ok_missing."""
    last = None
    for attempt in range(1, attempts + 1):
        try:
            r = requests.get(url, params=params, timeout=90)
            # S3 answers 403 instead of 404 for keys that do not exist when listing is not allowed.
            if ok_missing and r.status_code in (403, 404):
                return None
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last = e
            time.sleep(5 * attempt)
    raise last


def fetch_event(hour):
    """Event file for the given UTC hour, or None if the Lambda has not written one."""
    r = http_get(f"{EVENT_BASE}{EVENT_REGION}/{hour:%Y-%m-%dT%H}.json", ok_missing=True)
    return r.json() if r is not None else None


def fetch_updates(t0, before=WINDOW_BEFORE):
    start = datetime.fromtimestamp(t0 - before, timezone.utc)
    end = datetime.fromtimestamp(t0 + WINDOW_AFTER, timezone.utc)
    r = http_get(RIPESTAT_URL, params={
        "resource": PREFIX,
        "starttime": start.strftime("%Y-%m-%dT%H:%M:%S"),
        "endtime": end.strftime("%Y-%m-%dT%H:%M:%S"),
        "unix_timestamps": "true",
    })
    return r.json()["data"]["updates"]


def compute_delays(action, t0, updates):
    """Return (list of per-peer delays in seconds, number of unconverged peers)."""
    by_peer = defaultdict(list)
    for u in updates:
        attrs = u.get("attrs", {})
        ts = u["timestamp"]
        if attrs.get("target_prefix") != PREFIX or ts < int(t0) or ts > t0 + WINDOW_AFTER:
            continue
        by_peer[attrs["source_id"]].append(u)

    delays, unconverged = [], 0
    for peer_updates in by_peer.values():
        if action == "advertise":
            announces = [u for u in peer_updates
                         if u["type"] == "A" and (u["attrs"].get("path") or [None])[-1] == ORIGIN_ASN]
            if announces:
                delays.append(min(u["timestamp"] for u in announces) - t0)
        else:
            last = max(peer_updates, key=lambda u: (u["timestamp"], u["type"] == "W"))
            if last["type"] == "W":
                delays.append(last["timestamp"] - t0)
            else:
                unconverged += 1
    return delays, unconverged


def summarize(event, delays, unconverged):
    t0 = float(event["ts"])
    d = sorted(max(x, 0.0) for x in delays)
    hour = datetime.fromtimestamp(round(t0 / 3600) * 3600, timezone.utc)
    return {
        "event_time": hour.strftime(TIME_FMT),
        "action": event["action"],
        "t0": f"{t0:.2f}",
        "peers": len(d),
        "unconverged": unconverged,
        "min": f"{d[0]:.1f}",
        "p5": f"{percentile(d, 5):.1f}",
        "median": f"{percentile(d, 50):.1f}",
        "p95": f"{percentile(d, 95):.1f}",
        "max": f"{d[-1]:.1f}",
    }


def recent_peer_median(rows, n=48):
    """Median number of peers that sent an update (converged and unconverged) in the last n stored events,
    or None if there are too few to judge."""
    peers = sorted(int(r["peers"]) + int(r["unconverged"]) for _, r in sorted(rows.items())[-n:])
    return percentile(peers, 50) if len(peers) >= 6 else None


def early_changes(action, t0, updates):
    """Peers that already saw the change of this event before T0, the time of the AWS API call.
    advertise: announcements of the prefix with origin AS213151, withdraw: withdrawals, both in the PRE_WINDOW before T0.
    Returns {"peers", "first", "median", "last"} (seconds relative to T0, negative), or None if there is none."""
    letter = "A" if action == "advertise" else "W"
    first_by_peer = {}
    for u in updates:
        attrs = u.get("attrs", {})
        ts = u["timestamp"]
        if attrs.get("target_prefix") != PREFIX or u["type"] != letter or not (t0 - PRE_WINDOW <= ts < int(t0)):
            continue
        if letter == "A" and (attrs.get("path") or [None])[-1] != ORIGIN_ASN:
            continue
        peer = attrs["source_id"]
        first_by_peer[peer] = min(first_by_peer.get(peer, ts), ts)
    offsets = sorted(ts - t0 for ts in first_by_peer.values())
    if not offsets:
        return None
    return {"peers": len(offsets), "first": offsets[0], "median": percentile(offsets, 50), "last": offsets[-1]}


def anomaly_row(key, event, early):
    kind = "announced-before-t0" if event["action"] == "advertise" else "withdrawn-before-t0"
    return {"event_time": key, "action": event["action"], "t0": f"{float(event['ts']):.2f}", "kind": kind,
            "peers": early["peers"], "first": f"{early['first']:.0f}", "median": f"{early['median']:.0f}", "last": f"{early['last']:.0f}"}


def load_anomalies():
    if not ANOMALIES_PATH.exists():
        return {}
    with ANOMALIES_PATH.open(newline="") as f:
        return {row["event_time"]: row for row in csv.DictReader(f)}


def save_anomalies(anomalies):
    ANOMALIES_PATH.parent.mkdir(parents=True, exist_ok=True)
    with ANOMALIES_PATH.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ANOMALY_FIELDS, lineterminator="\n")
        w.writeheader()
        for key in sorted(anomalies):
            w.writerow(anomalies[key])


def load_rows():
    if not CSV_PATH.exists():
        return {}
    with CSV_PATH.open(newline="") as f:
        return {row["event_time"]: row for row in csv.DictReader(f)}


def save_rows(rows):
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CSV_PATH.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
        w.writeheader()
        for key in sorted(rows):
            w.writerow(rows[key])


def main(recompute=False):
    """Process all events that are not in the CSV yet. With recompute=True the CSV is rebuilt from the
    first event on, all stored rows are replaced (for example after a change of the window)."""
    rows = {} if recompute else load_rows()
    anomalies = {} if recompute else load_anomalies()
    now = datetime.now(timezone.utc)
    last_hour = (now - timedelta(hours=LAG_HOURS)).replace(minute=0, second=0, microsecond=0)
    hour = FIRST_EVENT if recompute else max((now - timedelta(days=BACKFILL_DAYS)).replace(minute=0, second=0, microsecond=0), FIRST_EVENT)
    added = errors = missing = 0
    while hour <= last_hour:
        key = hour.strftime(TIME_FMT)
        if key not in rows and key not in anomalies:
            try:
                event = fetch_event(hour)
                if event is None:
                    missing += 1
                else:
                    t0, action = float(event["ts"]), event["action"]
                    delays, unconverged = compute_delays(action, t0, fetch_updates(t0))
                    typical = recent_peer_median(rows)
                    seen = len(delays) + unconverged       # peers that sent any update, whether they converged or not
                    if typical and seen < MIN_PEER_RATIO * typical:
                        # Either RIPEstat does not have the data yet, or the change was already visible before the API call
                        early = early_changes(action, t0, fetch_updates(t0, before=PRE_WINDOW))
                        if early and early["peers"] >= MIN_PEER_RATIO * typical:
                            anomalies[key] = anomaly_row(key, event, early)
                            print(f"{key}: {anomalies[key]['kind']}: {early['peers']} peers, first {early['first']:+.0f} s, "
                                  f"median {early['median']:+.0f} s, last {early['last']:+.0f} s relative to T0, recorded as anomaly")
                        elif delays:
                            print(f"{key}: only {seen} peers sent updates (usually {typical:.0f}), RIS data incomplete, will retry")
                        else:
                            print(f"{key}: no RIS data yet, will retry")
                    elif delays:
                        rows[key] = summarize(event, delays, unconverged)
                        added += 1
                        note = f" unconverged={unconverged}" if unconverged else ""
                        print(f"{key}: {action} peers={len(delays)}{note} median={rows[key]['median']}s")
                    else:
                        print(f"{key}: no RIS data yet, will retry")
            except Exception as e:  # keep going so one bad hour does not block the rest
                errors += 1
                print(f"::warning::{key}: {e}")
        hour += timedelta(hours=1)
    save_rows(rows)
    save_anomalies(anomalies)
    print(f"added {added} events, {len(anomalies)} anomalies, {missing} hours without event file, {errors} errors, {len(rows)} total")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Collect the propagation times of the BYOIP test prefix.")
    ap.add_argument("--recompute", action="store_true", help="rebuild the CSV from the first event, replace all stored rows")
    sys.exit(main(recompute=ap.parse_args().recompute))
