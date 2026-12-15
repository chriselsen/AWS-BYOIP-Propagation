import importlib.util
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ripe-ris-byoip-client.py"
spec = importlib.util.spec_from_file_location("ris_client", SCRIPT)
ris = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ris)          # websocket-client is only imported when connecting

PREFIX = "2602:fb2a:ff::/48"
T0 = 1_800_000_000.5


def message(ts, announce=None, withdraw=None, host="rrc11.ripe.net", peer="2001:db8::1", asn="64500", mtype="UPDATE"):
    data = {"timestamp": ts, "host": host, "peer": peer, "peer_asn": asn, "type": mtype}
    if announce:
        data["announcements"] = [{"next_hop": "2001:db8::2", "prefixes": announce}]
    if withdraw:
        data["withdrawals"] = withdraw
    return {"type": "ris_message", "data": data}


def upd(kind, offset, peer="p1", host="rrc00"):
    return {"kind": kind, "ts": T0 + offset, "host": host, "peer": peer, "peer_asn": "64500"}


class Extract(unittest.TestCase):
    def test_announcement_and_withdrawal(self):
        a = ris.extract_updates(message(T0, announce=[PREFIX]), PREFIX)
        w = ris.extract_updates(message(T0, withdraw=[PREFIX]), PREFIX)
        self.assertEqual([u["kind"] for u in a], ["A"])
        self.assertEqual([u["kind"] for u in w], ["W"])
        self.assertEqual((a[0]["host"], a[0]["peer_asn"], a[0]["ts"]), ("rrc11.ripe.net", "64500", T0))

    def test_ignores_other_prefixes_and_other_messages(self):
        self.assertEqual(ris.extract_updates(message(T0, announce=["2001:db8::/32"]), PREFIX), [])
        self.assertEqual(ris.extract_updates(message(T0, announce=[PREFIX], mtype="KEEPALIVE"), PREFIX), [])
        self.assertEqual(ris.extract_updates({"type": "pong"}, PREFIX), [])
        self.assertEqual(ris.extract_updates({"type": "ris_message", "data": {}}, PREFIX), [])

    def test_prefix_is_compared_case_insensitive(self):
        self.assertEqual(len(ris.extract_updates(message(T0, announce=["2602:FB2A:FF::/48"]), PREFIX)), 1)


class Delays(unittest.TestCase):
    def test_advertise_uses_the_first_announcement_per_peer(self):
        d, unc = ris.compute_delays([upd("A", 20.25), upd("A", 25), upd("A", 30, peer="p2")], T0, "advertise", 180)
        self.assertEqual(sorted(round(v["delay"], 2) for v in d.values()), [20.25, 30.0])
        self.assertEqual(unc, [])

    def test_advertise_ignores_updates_outside_the_window_and_withdrawals(self):
        d, _ = ris.compute_delays([upd("A", -30), upd("A", 500, peer="p2"), upd("W", 10, peer="p3")], T0, "advertise", 180)
        self.assertEqual(d, {})

    def test_withdraw_needs_the_last_update_to_be_a_withdrawal(self):
        ups = [upd("A", 30, peer="p1"), upd("W", 90, peer="p1"),           # path hunting, then gone
               upd("W", 40, peer="p2"),
               upd("W", 50, peer="p3"), upd("A", 80, peer="p3")]            # still announced
        d, unc = ris.compute_delays(ups, T0, "withdraw", 1200)
        self.assertEqual(sorted(round(v["delay"]) for v in d.values()), [40, 90])
        self.assertEqual(unc, [("rrc00", "p3")])

    def test_withdrawal_wins_a_tie(self):
        d, unc = ris.compute_delays([upd("A", 60), upd("W", 60)], T0, "withdraw", 1200)
        self.assertEqual(len(d), 1)
        self.assertEqual(unc, [])

    def test_collectors_are_kept_apart(self):
        d, _ = ris.compute_delays([upd("A", 20, host="rrc00"), upd("A", 30, host="rrc11")], T0, "advertise", 180)
        self.assertEqual(len(d), 2)

    def test_slightly_early_timestamps_are_clamped_to_zero(self):
        d, _ = ris.compute_delays([upd("A", -0.5)], T0, "advertise", 180)
        self.assertEqual(list(d.values())[0]["delay"], 0.0)


class Helpers(unittest.TestCase):
    def test_summary(self):
        s = ris.summarize({i: {"delay": float(v)} for i, v in enumerate([10, 20, 30, 40, 50])})
        self.assertEqual((s["peers"], s["min"], s["median"], s["max"]), (5, 10, 30, 50))
        self.assertIsNone(ris.summarize({}))

    def test_nearest_hour(self):
        t = lambda h, m: datetime(2026, 12, 14, h, m, tzinfo=timezone.utc)
        self.assertEqual(ris.nearest_hour(t(5, 58)).hour, 6)
        self.assertEqual(ris.nearest_hour(t(6, 3)).hour, 6)
        self.assertEqual(ris.nearest_hour(t(6, 29)).hour, 6)
        self.assertEqual(ris.nearest_hour(t(6, 31)).hour, 7)
        self.assertEqual(ris.nearest_hour(datetime(2026, 12, 14, 23, 45, tzinfo=timezone.utc)).day, 15)


if __name__ == "__main__":
    unittest.main()
