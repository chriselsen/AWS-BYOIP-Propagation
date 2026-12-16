#!/usr/bin/env python3
"""
Measure the propagation time of the AWS BYOIP test prefix live, with the RIPE RIS Live feed.

The prefix is advertised every even and withdrawn every odd hour (UTC). The Lambda stores the exact
time of each action (T0) as https://byoip.as213151.net/events/<region>/<YYYY-MM-DDTHH>.json. This script
listens to RIS Live, reads T0 and prints for every RIS peer how many seconds after T0 it saw the change,
with the sub-second resolution of RIS Live (RIPEstat, which scripts/collect.py uses, has 1 second).

  pip install websocket-client
  python scripts/ripe-ris-byoip-client.py                  # event of the nearest full hour
  python scripts/ripe-ris-byoip-client.py --csv out.csv    # also write one line per peer
  python scripts/ripe-ris-byoip-client.py --t0 1797278407.06 --action advertise

Start it a minute before the full hour: RIS Live only streams what happens while you are connected,
updates that were sent before the start of the script are missed.
Delay of a peer: advertise = first announcement of the prefix after T0.
                 withdraw  = last update of the prefix, which has to be a withdrawal.
"""
import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

DEFAULT_PREFIX = "2602:fb2a:ff::/48"
EVENT_URL = "https://byoip.as213151.net/events/{region}/{hour}.json"
RIS_URL = "wss://ris-live.ripe.net/v1/ws/?client=aws-byoip-propagation-client-2"
DEFAULT_DURATION = {"advertise": 180, "withdraw": 3300}   # seconds after T0
HOUR_FMT = "%Y-%m-%dT%H"


def percentile(sorted_values, p):
    """Linear-interpolated percentile (p in 0..100) of an already sorted list."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    k = (len(sorted_values) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def nearest_hour(now):
    """The full UTC hour that is closest to now."""
    return (now + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)


def extract_updates(message, prefix):
    """Announcements and withdrawals of exactly this prefix in one RIS Live message.
    Returns a list of dicts: kind ("A" or "W"), ts, host, peer, peer_asn. Other messages give an empty list."""
    if message.get("type") != "ris_message":
        return []
    data = message.get("data") or {}
    if data.get("type") != "UPDATE":
        return []
    prefix = prefix.lower()
    kinds = []
    for ann in data.get("announcements") or []:
        if prefix in [p.lower() for p in ann.get("prefixes", [])]:
            kinds.append("A")
            break
    if prefix in [p.lower() for p in data.get("withdrawals") or []]:
        kinds.append("W")
    return [{"kind": k, "ts": float(data["timestamp"]), "host": data.get("host", "?"),
             "peer": data.get("peer", "?"), "peer_asn": str(data.get("peer_asn", "?"))} for k in kinds]


def compute_delays(updates, t0, action, window):
    """Per peer delay in seconds after t0. Returns (delays, unconverged), delays maps (host, peer) to a dict
    with delay and peer_asn, unconverged lists the peers whose last update of a withdraw is still an announcement."""
    by_peer = {}
    for u in updates:
        if t0 - 1 <= u["ts"] <= t0 + window:
            by_peer.setdefault((u["host"], u["peer"]), []).append(u)
    delays, unconverged = {}, []
    for key, ups in by_peer.items():
        if action == "advertise":
            announces = [u for u in ups if u["kind"] == "A"]
            if announces:
                first = min(announces, key=lambda u: u["ts"])
                delays[key] = {"delay": max(first["ts"] - t0, 0.0), "peer_asn": first["peer_asn"]}
        else:
            last = max(ups, key=lambda u: (u["ts"], u["kind"] == "W"))
            if last["kind"] == "W":
                delays[key] = {"delay": max(last["ts"] - t0, 0.0), "peer_asn": last["peer_asn"]}
            else:
                unconverged.append(key)
    return delays, unconverged


def summarize(delays):
    values = sorted(d["delay"] for d in delays.values())
    if not values:
        return None
    return {"peers": len(values), "min": values[0], "p5": percentile(values, 5), "median": percentile(values, 50),
            "p95": percentile(values, 95), "max": values[-1]}


def fetch_event(region, hour):
    """The event record of the Lambda for this hour, or None if it does not exist (yet)."""
    url = EVENT_URL.format(region=region, hour=hour.strftime(HOUR_FMT))
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):      # S3 answers 403 for keys that do not exist
            return None
        raise
    except (urllib.error.URLError, TimeoutError):
        return None


def connect(prefix):
    import websocket   # imported here so that the functions above work without the package
    ws = websocket.create_connection(RIS_URL, timeout=10)
    ws.settimeout(1.0)
    ws.send(json.dumps({"type": "ris_subscribe", "data": {"prefix": prefix, "moreSpecific": False}}))
    return ws


def listen(args):
    """Collect updates until T0 is known and the duration after it has passed. Returns (t0, action, updates, start)."""
    import websocket
    start = time.time()
    t0 = args.t0
    action = args.action
    hour = datetime.strptime(args.hour, HOUR_FMT).replace(tzinfo=timezone.utc) if args.hour else nearest_hour(datetime.now(timezone.utc))
    updates, ws, reconnects, last_poll, last_status = [], None, 0, 0.0, start
    while True:
        now = time.time()
        if t0 is None and now - last_poll >= 5:
            last_poll = now
            event = fetch_event(args.region, hour)
            if event:
                t0, action = float(event["ts"]), event["action"]
                print(f"Event {hour.strftime(HOUR_FMT)}: {action} at {datetime.fromtimestamp(t0, timezone.utc):%H:%M:%S.%f}"[:-3] + " UTC", file=sys.stderr)
        if t0 is None and now - start > args.wait:
            raise SystemExit(f"No event record for {hour.strftime(HOUR_FMT)} after {args.wait} seconds, use --t0 and --action")
        if t0 is not None and now > t0 + (args.duration or DEFAULT_DURATION[action]):
            break
        if now - last_status >= 30:
            last_status = now
            print(f"  {len(updates)} updates so far" + ("" if t0 else ", waiting for the event record"), file=sys.stderr)
        try:
            if ws is None:
                ws = connect(args.prefix)
            msg = json.loads(ws.recv())
        except websocket.WebSocketTimeoutException:
            continue
        except (websocket.WebSocketException, OSError, ValueError) as e:
            if isinstance(e, ValueError):
                continue                       # one malformed message, ignore it
            reconnects += 1
            print(f"  connection lost ({type(e).__name__}), reconnecting (updates in between are missed)", file=sys.stderr)
            ws = None
            time.sleep(2)
            continue
        updates.extend(extract_updates(msg, args.prefix))
    if ws is not None:
        ws.close()
    if reconnects:
        print(f"WARNING: reconnected {reconnects} time(s), the result may be incomplete", file=sys.stderr)
    return t0, action, updates, start


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--prefix", default=DEFAULT_PREFIX, help="prefix to follow (default %(default)s)")
    p.add_argument("--region", default="us-east-1", help="AWS region of the Lambda, selects the event records")
    p.add_argument("--hour", help="UTC hour of the event as YYYY-MM-DDTHH (default: the nearest full hour)")
    p.add_argument("--t0", type=float, help="Unix time of the AWS API call, instead of the event record")
    p.add_argument("--action", choices=["advertise", "withdraw"], help="needed with --t0")
    p.add_argument("--duration", type=int, help="seconds to listen after T0 (default 180 for advertise, 3300 for withdraw)")
    p.add_argument("--wait", type=int, default=600, help="seconds to wait for the event record (default %(default)s)")
    p.add_argument("--csv", help="write one line per peer to this file")
    p.add_argument("--quiet", action="store_true", help="only print the summary")
    args = p.parse_args(argv)
    if args.t0 is not None and not args.action:
        p.error("--t0 needs --action")

    t0, action, updates, start = listen(args)
    if start > t0:
        print(f"WARNING: started {start - t0:.0f} s after T0, updates before the start are missed and the delays are too long or peers are missing", file=sys.stderr)
    window = (args.duration or DEFAULT_DURATION[action]) + 1
    delays, unconverged = compute_delays(updates, t0, action, window)

    rows = sorted(((d["delay"], key[0], d["peer_asn"], key[1]) for key, d in delays.items()))
    if not args.quiet:
        print("delay[s]  collector            peer-asn  peer")
        for delay, host, asn, peer in rows:
            print(f"{delay:8.2f}  {host:20s} {asn:9s} {peer}")
    if args.csv:
        with open(args.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["delay_s", "collector", "peer_asn", "peer", "action", "t0"])
            for delay, host, asn, peer in rows:
                w.writerow([f"{delay:.3f}", host, asn, peer, action, f"{t0:.2f}"])
    s = summarize(delays)
    print(f"\n{action} at {t0:.2f} (UTC {datetime.fromtimestamp(t0, timezone.utc):%Y-%m-%d %H:%M:%S}), listened {window - 1} s")
    if s is None:
        print("no peer saw the change")
        return 1
    print(f"peers {s['peers']}  min {s['min']:.2f} s  5% {s['p5']:.2f} s  median {s['median']:.2f} s  95% {s['p95']:.2f} s  max {s['max']:.2f} s")
    if unconverged:
        print(f"{len(unconverged)} peer(s) still announced a path at the end")
    return 0


if __name__ == "__main__":
    sys.exit(main())
