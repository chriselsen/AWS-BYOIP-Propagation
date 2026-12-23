# AWS Bring your own IP addresses (BYOIP) propagation times 
This repository provides tools for the research of BGP propagation times for [AWS Bring-your-own-IP (BYOIP)](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-byoip.html)

**If you enjoy this work, please consider sponsoring:**

[![Buy Me A Coffee](https://raw.githubusercontent.com/chriselsen/chriselsen/main/buymeacoffee.png)](https://www.buymeacoffee.com/chriselsen)
[![Support via PayPal](https://raw.githubusercontent.com/chriselsen/chriselsen/main/paypal-donate.png)](https://www.paypal.me/christianelsen)
[![Sponsor on Github](https://raw.githubusercontent.com/chriselsen/chriselsen/main/github-sponsor.png)](https://github.com/sponsors/chriselsen)

## Current propagation times

### Last 7 days, one point per event
![](https://raw.githubusercontent.com/chriselsen/AWS-BYOIP-Propagation/graphs/hourly-propagation.png)

The graph is rebuilt automatically every 3 hours from the RIPE RIS data of the most recent hourly events. It shows how many seconds RIPE RIS peers needed to see the change after the AWS API call returned:
* **Advertise** (even UTC hours): until the peer has a route for the prefix.
* **Withdraw** (odd UTC hours): until the peer has dropped the route.
* The line is the median over all RIS peers, the shaded area covers the 5th to 95th percentile. The vertical axes of the two upper panels are logarithmic, so that a rare, very slow event does not flatten all the others. The bottom panel shows how many peers contributed to each event, its axis does not start at 0, so that small differences are visible.

The newest point is usually 4 to 8 hours old: the collector waits 4 hours until RIPEstat has published the RIS data of an event, and a scheduled run can start up to about 90 minutes late.

The numbers behind the graph, including the slowest peer per event, are in [data/propagation.csv](data/propagation.csv). Events that could not be measured are in [data/anomalies.csv](data/anomalies.csv) and are marked in the graph (see below). See [How the graphs are calculated](#how-the-graphs-are-calculated) for the method and its limits.

### Last 30 days, one point per day
![](https://raw.githubusercontent.com/chriselsen/AWS-BYOIP-Propagation/graphs/daily-propagation.png)

The daily summary shows the trend. For each UTC day and action the solid line is the median of that day's event medians, the shaded area runs from the fastest to the slowest event median of the day, and the dashed line is the highest 95th percentile of any event that day. The vertical axes are logarithmic, as in the graph above. The bottom panel counts the events per day, so incomplete days (the first and the current one) are easy to spot.

## What is BYOIP?
With [AWS BYOIP (VPC)](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-byoip.html) you can bring part or all of your publicly routable IPv4 or IPv6 address range from your on-premises network to your AWS account. You continue to control the address range, but by default, AWS advertises it on the internet. After you bring the address range to AWS, it appears in your AWS account as an address pool.

## BGP propagation times
When announcing or withdrawing a BGP prefix, these changes are not instantly visible throughout all autonomous systems (AS) that make up the Internet. Due to various factors, there are certain delays for this propagation. In the case of AWS BYOIP, in addition to the BGP propagation delay an additional internal processing delay after calling the [AdvertiseByoipCidr](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_AdvertiseByoipCidr.html) or [WithdrawByoipCidr](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_WithdrawByoipCidr.html) API has to be factored in. 

The tools in this repository should allow you to determine this propagation delay - consisting of the delay due to the processing of the AWS VPC API as well as the inherent delays of BGP route updates across the global Internet. 

## How does this work
For this project the IPv6 prefix ```2602:fb2a:ff::/48``` was set aside and [configured as AWS BYOIP](https://www.edge-cloud.net/2022/07/19/hands-on-with-aws-byoip/). In addition a Lambda script triggers regular announce and withdraw actions on this particular prefix. 
More specifically this AWS BYOIP range is announced every even hour (UTC) and withdrawn every odd hour (UTC). Therefore looking at BGP route tables at various places around the globe around this time will provide an indication of the propagation times. 

### Backend
On the "backend" side a [Lambda Script](https://github.com/chriselsen/AWS-BYOIP-Propagation/blob/main/backend/LambdaAnnounceWithdrawBYOIP.py) is triggered via [EventBridge every hour on the hour](https://docs.aws.amazon.com/lambda/latest/dg/services-cloudwatchevents-expressions.html). 

On even hours (UTC) the event action of "advertise" triggers the configured BYOIP CIDR to be advertised. 
On odd hours (UTC) the event action of "withdraw" causes the CIDR to be withdrawn.
As EventBridge triggered Lambda scripts start a few seconds after the full hour (advertise at about :00:06, withdraw at about :00:30), the exact timestamp of the last run
can be determined here: https://byoip.as213151.net/us-east-1.html

The Lambda is invoked by two EventBridge rules, one for even and one for odd hours. The payload of the rule must contain `action` (`advertise` or `withdraw`). The optional keys `CIDR`, `ASN`, `BUCKET` and `FILE` override the defaults (`2602:fb2a:ff::/48`, `213151`, `byoip.as213151.net`, `us-east-1.html`).

The status page above is overwritten every hour. To keep a permanent record, every scheduled run (within 5 minutes of the full hour) also writes `events/<aws-region>/<YYYY-MM-DDTHH>.json` to the same bucket, for example:
```
{"action": "withdraw", "prefix": "2602:fb2a:ff::/48", "asn": "213151", "region": "us-east-1", "ts": 1797224430.51}
```
`ts` is the Unix timestamp (in seconds) taken right after the AWS API call returned. It is the reference time (T0) for all propagation times in this repository. Manual test invocations at other times of the hour are not recorded.

If the API call fails, the Lambda raises the error, so the invocation is counted as failed in CloudWatch.

#### IAM role
The Lambda runs with a dedicated execution role that can only advertise and withdraw BYOIP ranges in `us-east-1`, write the status page and the event records of that region, and write its own logs. The trust policy and the permissions are in [backend/iam](backend/iam). Replace `<ACCOUNT_ID>` in `permissions-policy.json` with your AWS account ID before using it:
```
sed "s/<ACCOUNT_ID>/123456789012/" backend/iam/permissions-policy.json > /tmp/policy.json
aws iam create-role --role-name BYOIP_AdvertiseWithdraw_Lambda --assume-role-policy-document file://backend/iam/trust-policy.json
aws iam put-role-policy --role-name BYOIP_AdvertiseWithdraw_Lambda --policy-name BYOIP_AdvertiseWithdraw_Permissions --policy-document file:///tmp/policy.json
```
With this role a test event can only write `us-east-1.html`, so a test invocation with another `FILE` or `BUCKET` fails with `AccessDenied`.

### Frontend
You can run the "frontend" client - a [Python script](https://github.com/chriselsen/AWS-BYOIP-Propagation/blob/main/scripts/ripe-ris-byoip-client.py) that uses the [RIPE Routing Information Service Live (RIS Live) feed](https://ris-live.ripe.net/). RIS Live is a feed that offers BGP messages in real-time. It collects information from the RIS Route Collectors (RRCs) and uses a WebSocket JSON API to monitor and detect routing events around the world.

The script ([ripe-ris-byoip-client.py](scripts/ripe-ris-byoip-client.py)) listens to the BGP updates of the prefix, reads the exact time T0 of the AWS API call from the event record of the Lambda (see Backend above) and prints for every RIS peer how many seconds after T0 it saw the change, followed by a summary (peers, minimum, median, 95th percentile, maximum). The timestamps of RIS Live have a sub-second resolution, RIPEstat, which the graphs above use, has a resolution of 1 second.
```
pip install websocket-client
python scripts/ripe-ris-byoip-client.py                  # event of the nearest full hour
python scripts/ripe-ris-byoip-client.py --csv peers.csv  # also write one line per peer
python scripts/ripe-ris-byoip-client.py --help           # prefix, region, hour, duration, ...
```
Start it a minute before the full hour. RIS Live only streams what happens while you are connected, so updates sent before the start of the script are missed (the script warns if it started after T0). For an advertise it listens for 3 minutes (use `--duration 3300` to also wait for the slowest peers), for a withdraw for 55 minutes, because the slowest peers need that long: withdrawals have taken up to 50 minutes. For a withdraw a peer counts as converged when its last update of the prefix is a withdrawal.

Without the event record you can do the same by hand: compare the timestamp of a message received by a RIS Route Collector (RRC) with the timestamp from https://byoip.as213151.net/us-east-1.html on when the corresponding change at the source occurred.

As an alternative you can also look at the [RIPE Routing Information Service Live (RIS Live) feed](https://ris-live.ripe.net/) directly via a browser. 

## Examples

Below you can see the screenshot from ```https://ris-live.ripe.net/``` where an "announcement" UPDATE message was received from ASN 396998 by the RIS Route Collector [RRC11 -- NYIIX, New York City, New York, US](https://www.ris.ripe.net/peerlist/rrc11.shtml) at the timestamp 1700510430.03. 

![](https://raw.githubusercontent.com/chriselsen/AWS-BYOIP-Propagation/main/examples/BYOIP-RIPE-RIS-Output.png)

At that time, the output of ```https://byoip.as213151.net/us-east-1.html``` was:
```
aws-region: us-east-1
action: advertise
prefix: 2602:fb2a:ff::/48
asn: 213151
date: 2023-11-20 20:00:06 UTC
timestamp: 1700510406.78
```

Calculating the difference of these timestamps ( 1700510430.03 - 1700510406.78 = 23.25 ) will therefore allow you to determine that this particular ASN at NYIIX, New York City, New York, US had converged to have a path for the IPv6 prefix ```2602:fb2a:ff::/48``` at 23.25 seconds after the [AdvertiseByoipCidr](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_AdvertiseByoipCidr.html) API was called.

If you are only interested in learning when a certain ASN - e.g. AS213151 - receives the update, stick ```^213151``` into the "path" field if that ASN [peers with RIPE RIS](https://www.ris.ripe.net/peerlist/all.shtml) or ```213151``` otherwise. 

## Analyzing data

Using the [RIPE RIS AWS BYOIP script](scripts/ripe-ris-byoip-client.py) with `--csv` you can collect the above propagation time for multiple locations and ASN and create a histogram of the propagation delays. 

Below is an example from November 2023, where you can see that a majority of ASN have converged at around 18.3 seconds, as well as 19.3 seconds after the [AdvertiseByoipCidr](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_AdvertiseByoipCidr.html) API was called. The current graphs at the top show larger differences between events.

![](https://raw.githubusercontent.com/chriselsen/AWS-BYOIP-Propagation/main/examples/BYOIP-Propagation-Times.png)

## How the graphs are calculated
The two graphs at the top are regenerated by the [GitHub Actions workflow](.github/workflows/propagation.yml) every 3 hours. The images are published to the `graphs` branch, which holds only the latest version, so the history of `main` stays small. Use "Run workflow" in the Actions tab to change the number of days shown.

How it works:
1. The Lambda writes a permanent record of each event, including the exact timestamp T0, to `events/<aws-region>/<YYYY-MM-DDTHH>.json` next to the status page.
2. [scripts/collect.py](scripts/collect.py) reads events that are not yet in the CSV and requests the BGP updates for the prefix from [RIPEstat](https://stat.ripe.net/docs/02.data-api/bgp-updates.html) for the 55 minutes after T0. RIPEstat publishes RIS data with a delay of a few hours, so events younger than 4 hours are skipped (withdraws 5 hours, see below), as are events with fewer peers than usual: far fewer (under 50%) are retried for 14 days, slightly fewer (under 90%) for one day, because RIPEstat sometimes adds a RIS collector late.
3. Per RIS peer, the delay for an advertise is the first announcement after T0. For a withdraw it is the last update after T0, which has to be a withdrawal. Peers that still announce a path at the end of the window are counted as unconverged in the CSV. An event is only skipped (and retried) if very few peers sent any update at all, which means that RIPEstat does not have the data yet. A slow event is stored with its real numbers.

   Some events cannot be measured, or only partly: sometimes RIS peers already see the change **before** the AWS API call. The 2026-12-21 22:00 advertise is the extreme case, where 330 peers got the route about 2 minutes before the Lambda called `AdvertiseByoipCidr`. Peers that had the change at T0 are left out of the delays, because what they send after T0 are only path changes. If at least half of the usual peers had it, nothing is left to measure and the collector writes the event to `data/anomalies.csv` (peers, and the time of the first, the median and the last peer relative to T0, in seconds) instead of retrying it forever. If at least 20 peers had it (for example 154 peers at the 2026-12-21 18:00 and 2026-12-22 00:00 advertises), the event keeps its row in the CSV, made from the other peers, and is also written to `data/anomalies.csv` as `partly-announced-before-t0`. The graph marks both with a red cross and a dotted line and the legend entry "data issue", without the reason (that is in `data/anomalies.csv`), and the daily graph counts fully unmeasured events hatched in the events per day. Why AWS announced early is not known.
   The early announcements of an advertise start before the end of the 55 minute window of the withdraw before it. They are not peers that failed to withdraw, so the window of that withdraw ends where the early announcements begin (the 2026-12-21 17:00 withdraw was cut at 3289 s after T0). For this the collector processes a withdraw only when the advertise after it is old enough as well.
4. [scripts/graph.py](scripts/graph.py) draws the last 7 days with one point per event, and with `--daily` the last 30 days with one point per UTC day. Use "Run workflow" in the Actions tab to change the number of days of either graph.

RIPEstat timestamps have a resolution of 1 second, so these hourly numbers are coarser than the histogram above, which was made from RIS Live data.

## IPv4 vs IPv6
You might ask: "What about IPv4 or peers that don't support IPv6?" or "Can you also set this up with IPv4?". The short answers are: Internet peers that don't support IPv6 nowadays really need to get their act together. And between IPv4 and IPv6 the propagation times should be pretty much the same. Nevertheless, if you have a /24 public IPv4 prefix lying around that you want to donate for this project, let me know. 

## Changelog

* **2023-11-18:** Changed prefix to 2602:fb2a:ff::/48 and added support for [AWS BYOASN](https://docs.aws.amazon.com/vpc/latest/ipam/tutorials-byoasn.html) with the ASN 213151.
* **2026-12-14:** Added a GitHub Actions workflow that calculates the hourly propagation times from RIPEstat and draws a graph. The Lambda now also stores every event under `events/`.
* **2026-12-14:** Dedicated, locked-down execution role for the Lambda (see `backend/iam`). The Lambda raises API errors, so they show up as failed invocations. Added unit tests and a workflow that runs them on pull requests.
* **2026-12-14:** The collector processes events after 4 hours instead of 6, no longer looks for event records before the first one (2026-12-14T05:00Z) and the workflow runs every 3 hours. The graph is published on the `graphs` branch.
* **2026-12-14:** Added a daily summary graph of the last 30 days next to the graph of single events.
* **2026-12-15:** The RIS Live script reads T0 from the event record, prints the delay of every peer with a summary, can write a CSV file and reconnects when the connection drops.
* **2026-12-16:** The collector looks 55 minutes (was 20) after each event, because some withdrawals take almost an hour, and no longer skips slow events as incomplete. The workflow can rebuild the CSV (input `recompute`). The RIS Live script listens 55 minutes after a withdraw.
* **2026-12-16:** The graphs use logarithmic axes for the times, because single very slow withdrawals flattened the rest, and the peers panel shows the numbers zoomed in.
* **2026-12-23:** Events whose change was already visible before the AWS API call are recorded in `data/anomalies.csv` and marked in the graphs, instead of leaving an unexplained gap.
* **2026-12-23:** Peers that already had the change at T0 are left out of the delays. Events where at least 20 peers did are recorded as `partly-announced-before-t0` (or withdrawn). The window of a withdraw ends where the early announcements of the next advertise begin. Events with fewer than 90% of the usual peers are retried for a day, because RIPEstat sometimes receives the data of a RIS collector late.
* **2026-12-23:** The graphs mark events with a data issue with one legend entry instead of naming the reason.
