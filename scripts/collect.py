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
Peers that already had the change before T0 (the time of the AWS API call) cannot be measured and are left out.
If that is most of the peers, the event is not a measurement: it is recorded in data/anomalies.csv instead of
being retried forever. If it is at least MIN_EARLY_PEERS peers, the row is kept (without them) and the event is
recorded in data/anomalies.csv as partly announced / withdrawn before T0.
RIPEstat publishes RIS data with a delay of several hours, so only events older than
LAG_HOURS are processed (withdraws one hour more, see below). Events for which RIPEstat returns no data yet,
or only part of it, are retried on the next run until they fall out of the BACKFILL_DAYS window (RETRY_HOURS
for slightly incomplete data).
Delay definition per peer (RIPEstat timestamps have 1 second resolution):
  advertise: first announcement (A) for the prefix with origin AS213151 at or after T0.
  withdraw:  last update for the prefix within the window; counted only if it is a
             withdrawal (W). Peers whose last update is still an announcement are
             counted in the "unconverged" column.
The window is 55 minutes after T0. If the advertise one hour later was announced early, the window of the
withdraw ends where that early burst starts, otherwise the burst would count as peers that did not withdraw.
An event is skipped as "incomplete" only if few peers sent any update at all, a slow event with many unconverged
peers is stored with its real numbers.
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
MIN_PEER_RATIO = 0.5   # no row if fewer peers than this share of the recent median sent any update (no or very partial data), retried until BACKFILL_DAYS
GOOD_PEER_RATIO = 0.9  # fewer peers than this share (RIPEstat still misses some collectors): retried for RETRY_HOURS, then stored as it is
RETRY_HOURS = 24       # how long (after LAG_HOURS) an event with GOOD_PEER_RATIO > peers >= MIN_PEER_RATIO is retried
MIN_EARLY_PEERS = 20   # this many peers already in the target state at T0: the event is recorded as an anomaly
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


def last_update_before(t0, updates, window=PRE_WINDOW):
    """Latest update per peer in the `window` seconds before T0 (a withdrawal wins a tie within one second)."""
    last = {}
    for u in updates:
        attrs = u.get("attrs", {})
        ts = u["timestamp"]
        if attrs.get("target_prefix") != PREFIX or not (t0 - window <= ts < int(t0)):
            continue
        if u["type"] == "A" and (attrs.get("path") or [None])[-1] != ORIGIN_ASN:
            continue
        peer = attrs["source_id"]
        if peer not in last or (ts, u["type"] == "W") > (last[peer]["timestamp"], last[peer]["type"] == "W"):
            last[peer] = u
    return last


def already_in_target_state(action, t0, updates):
    """Peers whose latest update before T0 already is the result of this event: an announcement for an advertise,
    a withdrawal for a withdraw. Their delay after T0 cannot be measured (later updates are only path changes)."""
    letter = "A" if action == "advertise" else "W"
    return {peer for peer, u in last_update_before(t0, updates).items() if u["type"] == letter}


def compute_delays(action, t0, updates, skip=(), end=None):
    """Return (list of per-peer delays in seconds, number of unconverged peers).
    Peers in `skip` are ignored, `end` (a timestamp, default T0 + WINDOW_AFTER) is the last second that counts."""
    end = t0 + WINDOW_AFTER if end is None else min(end, t0 + WINDOW_AFTER)
    by_peer = defaultdict(list)
    for u in updates:
        attrs = u.get("attrs", {})
        ts = u["timestamp"]
        if attrs.get("target_prefix") != PREFIX or ts < int(t0) or ts > end or attrs["source_id"] in skip:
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


def early_changes(action, t0, updates, peers=None):
    """When the peers that already saw the change of this event before T0 (the time of the AWS API call) got it:
    the first announcement (advertise) or withdrawal (withdraw) of each peer in the PRE_WINDOW before T0, only for `peers` if given.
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
        if peers is not None and peer not in peers:
            continue
        first_by_peer[peer] = min(first_by_peer.get(peer, ts), ts)
    offsets = sorted(ts - t0 for ts in first_by_peer.values())
    if not offsets:
        return None
    return {"peers": len(offsets), "first": offsets[0], "median": percentile(offsets, 50), "last": offsets[-1],
            "p10": percentile(offsets, 10)}


def anomaly_row(key, event, early, partly):
    kind = "announced-before-t0" if event["action"] == "advertise" else "withdrawn-before-t0"
    if partly:
        kind = "partly-" + kind
    return {"event_time": key, "action": event["action"], "t0": f"{float(event['ts']):.2f}", "kind": kind,
            "peers": early["peers"], "first": f"{early['first']:.0f}", "median": f"{early['median']:.0f}", "last": f"{early['last']:.0f}"}


def next_burst_start(hour):
    """Timestamp at which the early announcements of the advertise in the following hour begin (a burst that starts
    before that advertise's T0 and would otherwise look like peers that did not withdraw), or None if there is none."""
    event = fetch_event(hour + timedelta(hours=1))
    if event is None or event["action"] != "advertise":
        return None
    t0 = float(event["ts"])
    updates = fetch_updates(t0, before=PRE_WINDOW)
    early = early_changes("advertise", t0, updates, peers=already_in_target_state("advertise", t0, updates))
    if early and early["peers"] >= MIN_EARLY_PEERS:
        return t0 + early["p10"]     # the 10th percentile ignores single peers that only change paths
    return None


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
                elif event["action"] == "withdraw" and hour + timedelta(hours=1) > last_hour:
                    pass      # the advertise that follows is not old enough yet, it can cut the window of this withdraw
                else:
                    t0, action = float(event["ts"]), event["action"]
                    updates = fetch_updates(t0, before=PRE_WINDOW)
                    early_peers = already_in_target_state(action, t0, updates)
                    end = None
                    if action == "withdraw":
                        burst = next_burst_start(hour)
                        end = burst - 1 if burst else None
                    delays, unconverged = compute_delays(action, t0, updates, skip=early_peers, end=end)
                    typical = recent_peer_median(rows)
                    seen = len(delays) + unconverged + len(early_peers)   # peers that sent any update, whether they converged or not
                    recent = now - hour < timedelta(hours=LAG_HOURS + RETRY_HOURS)
                    if not seen:
                        print(f"{key}: no RIS data yet, will retry")
                    elif typical and seen < MIN_PEER_RATIO * typical:
                        print(f"{key}: only {seen} peers sent updates (usually {typical:.0f}), RIS data incomplete, will retry")
                    elif typical and seen < GOOD_PEER_RATIO * typical and recent:
                        print(f"{key}: {seen} peers sent updates (usually {typical:.0f}), RIS data may be incomplete, will retry")
                    elif typical and len(early_peers) >= MIN_PEER_RATIO * typical:
                        # Most peers had the change before the API call, there is nothing to measure afterwards
                        early = early_changes(action, t0, updates, peers=early_peers)
                        anomalies[key] = anomaly_row(key, event, early, partly=False)
                        print(f"{key}: {anomalies[key]['kind']}: {early['peers']} peers, first {early['first']:+.0f} s, "
                              f"median {early['median']:+.0f} s, last {early['last']:+.0f} s relative to T0, recorded as anomaly")
                    elif delays:
                        if len(early_peers) >= MIN_EARLY_PEERS:
                            early = early_changes(action, t0, updates, peers=early_peers)
                            anomalies[key] = anomaly_row(key, event, early, partly=True)
                            print(f"{key}: {anomalies[key]['kind']}: {early['peers']} peers, first {early['first']:+.0f} s, "
                                  f"median {early['median']:+.0f} s, last {early['last']:+.0f} s relative to T0, they are left out of the row")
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
