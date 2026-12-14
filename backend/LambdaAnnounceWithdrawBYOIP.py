"""
Lambda script that is triggered via EventBridge every hour on the hour
https://docs.aws.amazon.com/lambda/latest/dg/services-cloudwatchevents-expressions.html
On even hours (UTC) the event action of "advertise" triggeres the configured BYOIP CIDR to be advertised. 
On uneven hours (UTC) the event action of "withdraw" causes the CIDR to be withdrawn.
As EventBridge triggered Lambda scripts run with a slight random delay, the exact timestamp of the last run
can be determined here: https://byoip.as213151.net/us-east-1.html

The EventBridge payload must contain "action" and can optionally override CIDR, ASN, BUCKET and FILE.
Every successful scheduled run (within 5 minutes of the full hour) also writes events/<aws-region>/<YYYY-MM-DDTHH>.json to the bucket. These files
are the permanent record of the exact timestamps and are read by scripts/collect.py.
"""
import json
import boto3
import time
import os
import traceback
from datetime import datetime, timezone

print("Boto Version: " + boto3.__version__)

def lambda_handler(event, context):
    runtime_region = os.environ['AWS_REGION']
    client = boto3.client('ec2')
    
    try:
        CIDR = event.get('CIDR', "2602:fb2a:ff::/48")
        ASN = event.get('ASN', "213151")
        BUCKET = event.get('BUCKET', "byoip.as213151.net")
        FILE = event.get('FILE', "us-east-1.html")
        if event["action"] == "advertise":
            response = client.advertise_byoip_cidr(
                Cidr=CIDR,
                Asn=ASN,
                DryRun=False
            )
        elif event["action"] == "withdraw":
            response = client.withdraw_byoip_cidr(
                Cidr=CIDR,
                DryRun=False
            )
        else:
            response = []
    except Exception:
        # Re-raise so that the invocation is counted as failed (Errors metric, alarms, async retries).
        print(traceback.format_exc())
        raise
    
    ts = round(time.time(), 2)
    # Default to the requested action, so an unexpected state returned by the API cannot leave
    # "status" unset. Only an unknown action (e.g. a test event) results in "Unknown".
    status = event["action"] if event["action"] in ("advertise", "withdraw") else "Unknown"
    try:
        state = response["ByoipCidr"]["State"]
        if state == "advertised":
            status = "advertise"
        elif state == "provisioned":
            status = "withdraw"
        else:
            print("Unexpected state returned by the API: " + str(state))
    except (KeyError, TypeError):
        pass
    
    results_str = "aws-region: " + runtime_region + "<br>action: " + status + "<br>prefix: " + CIDR + "<br>asn: " + ASN + "<br>date: " + datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC') + "<br>timestamp: " + str(ts)
    s3 = boto3.resource('s3')
    object = s3.Object(BUCKET, FILE)
    object.put(Body=results_str, ContentType='text/html')
    
    print(results_str.replace("<br>", "\n"))

    # The page above is overwritten every hour. Keep a permanent record of each event as well.
    # Manual test invocations (more than 5 minutes away from the full hour) are not recorded,
    # otherwise they would overwrite the record of the scheduled event of that hour.
    # A failure here must never affect the advertise/withdraw itself, so it is only logged.
    hour_mark = round(ts / 3600) * 3600
    if status in ("advertise", "withdraw") and abs(ts - hour_mark) <= 300:
        try:
            event_hour = datetime.fromtimestamp(hour_mark, timezone.utc)
            s3.Object(BUCKET, "events/" + runtime_region + "/" + event_hour.strftime('%Y-%m-%dT%H') + ".json").put(
                Body=json.dumps({"action": status, "prefix": CIDR, "asn": ASN, "region": runtime_region, "ts": ts}),
                ContentType='application/json'
            )
        except Exception:
            print("Could not write event record: " + traceback.format_exc())
    
    return {
        'statusCode': 200,
        'body': status + " " + str(ts)
    }
