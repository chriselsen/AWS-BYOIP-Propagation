#!/usr/bin/env python3
"""
Collect hourly BGP propagation times for the AWS BYOIP test prefix.

For every announce/withdraw event written by the Lambda (see backend/), this script
  1. downloads the event file with the exact action timestamp T0,
  2. asks RIPEstat for the RIS BGP updates seen for the prefix around T0,
  3. computes, per RIS peer, how many seconds after T0 the change became visible,
  4. appends one summary row per event to data/propagation.csv.

Events that are already in the CSV are skipped, so the script can be re-run at any time.
RIPEstat publishes RIS data with a delay of several hours, so only events older than
LAG_HOURS are processed. Events for which RIPEstat returns no data yet are retried on the
next run until they fall out of the BACKFILL_DAYS window.

Delay definition per peer (RIPEstat timestamps have 1 second resolution):
  advertise: first announcement (A) for the prefix with origin AS213151 at or after T0.
  withdraw:  last update for the prefix within the window; counted only if it is a
             withdrawal (W). Peers whose last update is still an announcement are
             counted in the "unconverged" column.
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
MIN_PEER_RATIO = 0.5   # skip an event with fewer peers than this share of the recent median (partial data)
BACKFILL_DAYS = 14     # how far back to look for events that are not in the CSV yet
FIRST_EVENT = datetime(2026, 12, 14, 5, tzinfo=timezone.utc)  # first hour with an event record, nothing exists before
WINDOW_BEFORE = 60     # seconds before T0 to request from RIPEstat
WINDOW_AFTER = 1200    # seconds after T0 that count towards convergence (withdrawals take minutes)

CSV_PATH = Path(__file__).resolve().parent.parent / "data" / "propagation.csv"
FIELDS = ["event_time", "action", "t0", "peers", "unconverged", "min", "p5", "median", "p95", "max"]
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


def fetch_updates(t0):
    start = datetime.fromtimestamp(t0 - WINDOW_BEFORE, timezone.utc)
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
    """Median peer count of the last n stored events, or None if there are too few to judge."""
    peers = sorted(int(r["peers"]) for _, r in sorted(rows.items())[-n:])
    return percentile(peers, 50) if len(peers) >= 6 else None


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


def main():
    rows = load_rows()
    now = datetime.now(timezone.utc)
    last_hour = (now - timedelta(hours=LAG_HOURS)).replace(minute=0, second=0, microsecond=0)
    hour = max((now - timedelta(days=BACKFILL_DAYS)).replace(minute=0, second=0, microsecond=0), FIRST_EVENT)

    added = errors = missing = 0
    while hour <= last_hour:
        key = hour.strftime(TIME_FMT)
        if key not in rows:
            try:
                event = fetch_event(hour)
                if event is None:
                    missing += 1
                else:
                    delays, unconverged = compute_delays(event["action"], float(event["ts"]), fetch_updates(float(event["ts"])))
                    typical = recent_peer_median(rows)
                    if delays and typical and len(delays) < MIN_PEER_RATIO * typical:
                        print(f"{key}: only {len(delays)} peers (usually {typical:.0f}), RIS data incomplete, will retry")
                    elif delays:
                        rows[key] = summarize(event, delays, unconverged)
                        added += 1
                        print(f"{key}: {event['action']} peers={len(delays)} median={rows[key]['median']}s")
                    else:
                        print(f"{key}: no RIS data yet, will retry")
            except Exception as e:  # keep going so one bad hour does not block the rest
                errors += 1
                print(f"::warning::{key}: {e}")
        hour += timedelta(hours=1)

    save_rows(rows)
    print(f"added {added} events, {missing} hours without event file, {errors} errors, {len(rows)} total")


if __name__ == "__main__":
    sys.exit(main())
