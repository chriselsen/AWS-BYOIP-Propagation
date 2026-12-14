import importlib.util
import os
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

LAMBDA = Path(__file__).resolve().parent.parent / "backend" / "LambdaAnnounceWithdrawBYOIP.py"
HOUR = 1_800_000_000 - (1_800_000_000 % 3600)       # a full hour mark


class FakeS3:
    def __init__(self, fail_events=False):
        self.store, self.fail_events = {}, fail_events

    def Object(self, bucket, key):
        outer = self

        class Obj:
            def put(self, Body, ContentType):
                if outer.fail_events and key.startswith("events/"):
                    raise RuntimeError("AccessDenied")
                outer.store[(bucket, key)] = Body
        return Obj()


def load_lambda(ec2, s3):
    boto3 = types.ModuleType("boto3")
    boto3.__version__ = "fake"
    boto3.client = lambda name: ec2
    boto3.resource = lambda name: s3
    with mock.patch.dict(sys.modules, {"boto3": boto3}):
        spec = importlib.util.spec_from_file_location("byoip_lambda", LAMBDA)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class FakeEC2:
    def __init__(self, state="advertised", error=None):
        self.state, self.error = state, error

    def advertise_byoip_cidr(self, **kw):
        if self.error:
            raise self.error
        return {"ByoipCidr": {"State": self.state}}

    def withdraw_byoip_cidr(self, **kw):
        return {"ByoipCidr": {"State": "provisioned"}}


class LambdaTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ, {"AWS_REGION": "us-east-1"})
        patch.start()
        self.addCleanup(patch.stop)

    def invoke(self, event, ec2=None, s3=None, offset=6.0):
        s3 = s3 or FakeS3()
        module = load_lambda(ec2 or FakeEC2(), s3)
        with mock.patch.object(module.time, "time", return_value=HOUR + offset):
            return module.lambda_handler(event, None), s3.store

    def test_scheduled_advertise_writes_page_and_event_record(self):
        result, store = self.invoke({"action": "advertise"})
        self.assertEqual(result["statusCode"], 200)
        self.assertIn("action: advertise", store[("byoip.as213151.net", "us-east-1.html")])
        keys = [k for _, k in store if k.startswith("events/us-east-1/")]
        self.assertEqual(len(keys), 1)
        self.assertRegex(keys[0], r"^events/us-east-1/\d{4}-\d\d-\d\dT\d\d\.json$")

    def test_run_slightly_before_the_hour_is_recorded_for_that_hour(self):
        _, early = self.invoke({"action": "advertise"}, offset=-20.0)
        _, late = self.invoke({"action": "advertise"}, offset=20.0)
        self.assertEqual([k for _, k in early if k.startswith("events/")], [k for _, k in late if k.startswith("events/")])

    def test_manual_run_away_from_the_hour_is_not_recorded(self):
        _, store = self.invoke({"action": "advertise"}, offset=20 * 60)
        self.assertEqual([k for _, k in store if k.startswith("events/")], [])
        self.assertIn(("byoip.as213151.net", "us-east-1.html"), store)

    def test_failing_event_record_does_not_fail_the_run(self):
        result, store = self.invoke({"action": "withdraw"}, s3=FakeS3(fail_events=True))
        self.assertEqual(result["statusCode"], 200)
        self.assertIn("action: withdraw", store[("byoip.as213151.net", "us-east-1.html")])

    def test_unexpected_api_state_falls_back_to_requested_action(self):
        result, store = self.invoke({"action": "advertise"}, ec2=FakeEC2(state="pending-advertisement"))
        self.assertEqual(result["statusCode"], 200)
        self.assertTrue(result["body"].startswith("advertise "))

    def test_unknown_action_writes_unknown_and_no_event(self):
        result, store = self.invoke({"action": "noop", "FILE": "test.html"})
        self.assertIn("action: Unknown", store[("byoip.as213151.net", "test.html")])
        self.assertEqual([k for _, k in store if k.startswith("events/")], [])

    def test_api_error_is_raised(self):
        with self.assertRaises(RuntimeError):
            self.invoke({"action": "advertise"}, ec2=FakeEC2(error=RuntimeError("boom")))

    def test_event_payload_can_override_settings(self):
        _, store = self.invoke({"action": "advertise", "BUCKET": "other", "FILE": "x.html"})
        self.assertIn(("other", "x.html"), store)


if __name__ == "__main__":
    unittest.main()
