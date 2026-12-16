import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import collect  # noqa: E402

T0 = 1_800_000_000.5


def upd(peer, kind, offset, prefix=collect.PREFIX, path=None):
    attrs = {"source_id": peer, "target_prefix": prefix}
    if kind == "A":
        attrs["path"] = path or [64500, collect.ORIGIN_ASN]
    return {"timestamp": int(T0) + offset, "type": kind, "attrs": attrs}


class Percentile(unittest.TestCase):
    def test_values(self):
        self.assertEqual(collect.percentile([5.0], 95), 5.0)
        self.assertEqual(collect.percentile([1, 2, 3, 4, 5], 50), 3)
        self.assertAlmostEqual(collect.percentile([0, 10], 25), 2.5)


class AdvertiseDelays(unittest.TestCase):
    def test_first_announcement_per_peer(self):
        d, unconverged = collect.compute_delays("advertise", T0, [
            upd("a", "A", 20), upd("a", "A", 25), upd("b", "A", 30)])
        self.assertEqual(sorted(d), [int(T0) + 20 - T0, int(T0) + 30 - T0])
        self.assertEqual(unconverged, 0)

    def test_ignores_unrelated_updates(self):
        d, _ = collect.compute_delays("advertise", T0, [
            upd("a", "A", -5),                                  # before T0
            upd("b", "A", collect.WINDOW_AFTER + 10),            # after the window
            upd("c", "A", 20, prefix="2001:db8::/48"),           # other prefix
            upd("d", "A", 20, path=[64500, 64501]),              # other origin AS
            upd("e", "W", 20),                                   # withdrawal
        ])
        self.assertEqual(d, [])


class WithdrawDelays(unittest.TestCase):
    def test_last_update_must_be_withdrawal(self):
        d, unconverged = collect.compute_delays("withdraw", T0, [
            upd("a", "A", 30), upd("a", "W", 90),                # path hunting, then gone
            upd("b", "W", 40),
            upd("c", "W", 50), upd("c", "A", 80),                # still announced at the end
        ])
        self.assertEqual(sorted(d), [int(T0) + 40 - T0, int(T0) + 90 - T0])
        self.assertEqual(unconverged, 1)

    def test_a_peer_that_needs_50_minutes_is_still_counted(self):
        d, unconverged = collect.compute_delays("withdraw", T0, [upd("a", "A", 30), upd("a", "W", 3000)])
        self.assertEqual(sorted(d), [int(T0) + 3000 - T0])
        self.assertEqual(unconverged, 0)
        d, _ = collect.compute_delays("withdraw", T0, [upd("a", "W", collect.WINDOW_AFTER + 60)])      # after the window
        self.assertEqual(d, [])
        self.assertLess(collect.WINDOW_AFTER, 3600)               # the next event starts 3600 s after T0

    def test_withdrawal_wins_a_tie_within_one_second(self):
        d, unconverged = collect.compute_delays("withdraw", T0, [upd("a", "A", 60), upd("a", "W", 60)])
        self.assertEqual(len(d), 1)
        self.assertEqual(unconverged, 0)


class Summary(unittest.TestCase):
    def test_hour_is_rounded_to_nearest_full_hour(self):
        ev = {"action": "advertise", "ts": datetime(2026, 12, 14, 4, 59, 58, tzinfo=timezone.utc).timestamp()}
        row = collect.summarize(ev, [10.0, 20.0, 30.0], 2)
        self.assertEqual(row["event_time"], "2026-12-14T05:00:00Z")
        self.assertEqual((row["peers"], row["unconverged"], row["median"], row["max"]), (3, 2, "20.0", "30.0"))

    def test_negative_delays_are_clamped_to_zero(self):
        row = collect.summarize({"action": "advertise", "ts": T0}, [-0.5, 5.0], 0)
        self.assertEqual(row["min"], "0.0")


class PeerMedian(unittest.TestCase):
    def test_needs_enough_rows(self):
        row = {"peers": "300", "unconverged": "0"}
        self.assertIsNone(collect.recent_peer_median({f"k{i}": row for i in range(5)}))
        self.assertEqual(collect.recent_peer_median({f"k{i}": row for i in range(6)}), 300)

    def test_unconverged_peers_count_as_peers_that_sent_updates(self):
        row = {"peers": "250", "unconverged": "50"}
        self.assertEqual(collect.recent_peer_median({f"k{i}": row for i in range(6)}), 300)


class Main(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patch = mock.patch.object(collect, "CSV_PATH", Path(self.tmp.name) / "p.csv")
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)
        now = datetime.now(timezone.utc)
        self.last = (now - timedelta(hours=collect.LAG_HOURS)).replace(minute=0, second=0, microsecond=0)
        # enough stored history so that the incomplete-data check is active
        rows = {}
        for i in range(8):
            key = (now - timedelta(days=30, hours=i)).strftime(collect.TIME_FMT)
            rows[key] = {f: "0" for f in collect.FIELDS}
            rows[key].update(event_time=key, peers="300")
        collect.save_rows(rows)

    def run_main(self, peers_for_last_hour, event_missing=False):
        last_ts = self.last.timestamp() + 6

        def fake_event(hour):
            if event_missing and hour == self.last:
                return None
            return {"action": "advertise" if hour.hour % 2 == 0 else "withdraw", "ts": hour.timestamp() + 6}

        def fake_updates(t0):
            n = peers_for_last_hour if int(t0) == int(last_ts) else 300
            kind = "A" if datetime.fromtimestamp(t0, timezone.utc).hour % 2 == 0 else "W"
            return [{"timestamp": int(t0) + 20, "type": kind,
                     "attrs": {"source_id": f"p{i}", "target_prefix": collect.PREFIX, "path": [1, collect.ORIGIN_ASN]}}
                    for i in range(n)]

        with mock.patch.object(collect, "BACKFILL_DAYS", 1), \
                mock.patch.object(collect, "fetch_event", fake_event), \
                mock.patch.object(collect, "fetch_updates", fake_updates):
            collect.main()
        return collect.load_rows()

    def test_incomplete_event_is_skipped_then_stored_when_complete(self):
        key = self.last.strftime(collect.TIME_FMT)
        self.assertNotIn(key, self.run_main(peers_for_last_hour=100))
        self.assertIn(key, self.run_main(peers_for_last_hour=300))

    def test_slow_event_with_many_unconverged_peers_is_stored(self):
        """A withdraw that takes very long is real data, not an incomplete RIPEstat result."""
        last = self.last

        def fake_event(hour):
            return {"action": "withdraw", "ts": hour.timestamp() + 6} if hour == last else None

        def fake_updates(t0):
            attrs = lambda i, a: {"source_id": f"p{i}", "target_prefix": collect.PREFIX, "path": [1, collect.ORIGIN_ASN]} if a else {"source_id": f"p{i}", "target_prefix": collect.PREFIX}
            ups = [{"timestamp": int(t0) + 20, "type": "W", "attrs": attrs(i, False)} for i in range(300)]
            # 200 peers announce another path afterwards, their last update is an announcement
            ups += [{"timestamp": int(t0) + 30, "type": "A", "attrs": attrs(i, True)} for i in range(200)]
            return ups

        with mock.patch.object(collect, "BACKFILL_DAYS", 1), \
                mock.patch.object(collect, "fetch_event", fake_event), \
                mock.patch.object(collect, "fetch_updates", fake_updates):
            collect.main()
        row = collect.load_rows()[last.strftime(collect.TIME_FMT)]
        self.assertEqual((row["peers"], row["unconverged"]), ("100", "200"))

    def test_recompute_replaces_all_rows_from_the_first_event(self):
        first = self.last - timedelta(hours=2)
        seeded = set(collect.load_rows())
        asked = []

        def fake_event(hour):
            asked.append(hour)
            return {"action": "advertise", "ts": hour.timestamp() + 6}

        def fake_updates(t0):
            return [{"timestamp": int(t0) + 20, "type": "A",
                     "attrs": {"source_id": f"p{i}", "target_prefix": collect.PREFIX, "path": [1, collect.ORIGIN_ASN]}} for i in range(300)]

        with mock.patch.object(collect, "FIRST_EVENT", first), \
                mock.patch.object(collect, "fetch_event", fake_event), \
                mock.patch.object(collect, "fetch_updates", fake_updates):
            collect.main(recompute=True)
        rows = collect.load_rows()
        self.assertEqual(sorted(rows), [(first + timedelta(hours=i)).strftime(collect.TIME_FMT) for i in range(3)])
        self.assertFalse(seeded & set(rows))                     # the seeded rows are gone
        self.assertEqual(min(asked), first)

    def test_missing_event_file_is_ignored(self):
        key = self.last.strftime(collect.TIME_FMT)
        self.assertNotIn(key, self.run_main(peers_for_last_hour=300, event_missing=True))

    def test_hours_before_the_first_event_are_not_requested(self):
        first = (datetime.now(timezone.utc) - timedelta(hours=collect.LAG_HOURS + 3)).replace(minute=0, second=0, microsecond=0)
        asked = []
        with mock.patch.object(collect, "FIRST_EVENT", first), \
                mock.patch.object(collect, "BACKFILL_DAYS", 30), \
                mock.patch.object(collect, "fetch_event", lambda hour: asked.append(hour)):
            collect.main()
        self.assertEqual(min(asked), first)
        self.assertEqual(len(asked), 4)                      # first .. now - LAG_HOURS

    def test_stored_events_are_not_requested_again(self):
        self.run_main(peers_for_last_hour=300)
        with mock.patch.object(collect, "BACKFILL_DAYS", 1), \
                mock.patch.object(collect, "fetch_event", return_value=None) as fetch:
            collect.main()
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
