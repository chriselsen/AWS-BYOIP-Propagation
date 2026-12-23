import sys
import tempfile
import unittest
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import graph  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402


class GraphSmokeTests(unittest.TestCase):
    def render(self, rows, demo=False):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "sub" / "g.png"
            graph.draw(rows, 7, out, demo=demo)
            return out.read_bytes()[:8]

    def test_empty_data_renders(self):
        self.assertEqual(self.render([]), b"\x89PNG\r\n\x1a\n")

    def test_demo_data_renders(self):
        self.assertEqual(self.render(graph.demo_rows(7), demo=True), b"\x89PNG\r\n\x1a\n")

    def test_gaps_are_marked_with_nan(self):
        rows = [r for r in graph.demo_rows(2) if r["action"] == "advertise"]
        xs, cols = graph.series(rows, "advertise")
        self.assertGreater(len(xs), len(rows))                   # NaN rows were inserted at the gap
        self.assertTrue(any(v != v for v in cols["median"]))


def row(day, hour, action, median, p95=100.0, peers=335):
    return {"time": datetime(2026, 12, day, hour, tzinfo=timezone.utc), "action": action, "peers": peers,
            "min": 1.0, "p5": 2.0, "median": median, "p95": p95, "max": 999.0}


class DailyTests(unittest.TestCase):
    def test_daily_stats(self):
        rows = [row(1, 0, "advertise", 10, p95=50), row(1, 2, "advertise", 30, p95=90), row(1, 4, "advertise", 20, p95=70),
                row(1, 1, "withdraw", 500), row(2, 0, "advertise", 12)]
        st = graph.daily_stats(rows, "advertise")
        self.assertEqual([s["events"] for s in st], [3, 1])
        self.assertEqual((st[0]["median"], st[0]["lo"], st[0]["hi"], st[0]["p95"]), (20, 10, 30, 90))
        self.assertEqual(len(graph.daily_stats(rows, "withdraw")), 1)         # other action is not mixed in

    def test_days_use_utc_midnight(self):
        st = graph.daily_stats([row(1, 23, "advertise", 5), row(2, 0, "advertise", 7)], "advertise")
        self.assertEqual([s["events"] for s in st], [1, 1])

    def test_missing_days_become_nan(self):
        st = graph.daily_stats([row(1, 0, "advertise", 10), row(4, 0, "advertise", 20)], "advertise")
        xs, cols = graph.daily_series(st)
        self.assertEqual(len(xs), 4)                                             # day 1, two empty days, day 4
        self.assertEqual([v != v for v in cols["median"]], [False, True, True, False])

    def test_daily_graph_renders(self):
        for rows, demo in (([], False), (graph.demo_rows(30), True)):
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "d.png"
                graph.draw_daily(rows, 30, out, demo=demo)
                self.assertEqual(out.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


class AxisTests(unittest.TestCase):
    def fig(self, rows, daily=False):
        with tempfile.TemporaryDirectory() as tmp, warnings.catch_warnings():
            warnings.simplefilter("error")                                   # no warnings from the log axes
            f = (graph.draw_daily(rows, 30, Path(tmp) / "g.png") if daily else graph.draw(rows, 7, Path(tmp) / "g.png"))
        self.addCleanup(plt.close, f)
        return f

    def test_clip_for_log(self):
        out = graph.clip_for_log([0.0, 0.4, 7.5, float("nan")])
        self.assertEqual(out[:3], [1.0, 1.0, 7.5])
        self.assertTrue(out[3] != out[3])

    def test_log_axis_limits_surround_the_data(self):
        rows = [row(14, h, "withdraw", 200, p95=300) for h in (1, 3, 5)] + [row(14, 7, "withdraw", 2300, p95=2400)]
        for r in rows:
            r["p5"] = 100.0                                                      # realistic 5th percentile of a withdraw
        ax = self.fig(rows).axes[1]
        self.assertEqual(ax.get_yscale(), "log")
        lo, hi = ax.get_ylim()
        self.assertLessEqual(lo, 100)                                           # below the 5th percentile values
        self.assertGreaterEqual(hi, 2400)                                       # above the outlier
        self.assertLess(hi / lo, 200)                                           # ... but not absurdly wide

    def test_advertise_and_withdraw_panels_and_the_daily_panels_are_logarithmic(self):
        rows = graph.demo_rows(7)
        self.assertEqual([a.get_yscale() for a in self.fig(rows).axes[:2]], ["log", "log"])
        self.assertEqual([a.get_yscale() for a in self.fig(rows, daily=True).axes[:2]], ["log", "log"])

    def test_zero_seconds_do_not_break_the_log_axis(self):
        r = row(14, 1, "advertise", 0.0, p95=5.0)
        r["p5"] = 0.0
        self.fig([r, row(14, 3, "advertise", 20.0)])                           # would warn without clipping

    def test_empty_graph_has_usable_log_axes(self):
        f = self.fig([])
        for ax in f.axes[:2]:
            self.assertEqual(ax.get_yscale(), "log")
            self.assertGreater(ax.get_ylim()[0], 0)

    def test_peers_panel_is_zoomed_to_the_data(self):
        f = self.fig([row(14, h, "advertise" if h % 2 == 0 else "withdraw", 30, peers=332 + h % 5) for h in range(8)])
        lo, hi = f.axes[2].get_ylim()
        self.assertGreater(lo, 300)                                              # does not start at 0
        self.assertLess(hi - lo, 20)
        self.assertEqual(len(f.axes[2].lines), 2)                                # one line per action


class AnomalyTests(unittest.TestCase):
    def anomaly(self, day=14, action="advertise", kind="announced-before-t0"):
        return {"time": datetime(2026, 12, day, 22, tzinfo=timezone.utc), "action": action, "kind": kind, "peers": 330,
                "first": -132.0, "median": -131.0, "last": -25.0}

    def test_read_anomalies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.csv"
            self.assertEqual(graph.read_anomalies(path), [])                         # no file is fine
            path.write_text("event_time,action,t0,kind,peers,first,median,last\n"
                            "2026-12-21T22:00:00Z,advertise,1797890406.55,announced-before-t0,330,-132,-131,-25\n")
            a = graph.read_anomalies(path)
            self.assertEqual((a[0]["action"], a[0]["kind"], a[0]["peers"], a[0]["median"]), ("advertise", "announced-before-t0", 330, -131.0))

    def test_graph_marks_the_anomaly_in_the_matching_panel_with_a_legend_entry(self):
        rows = [row(14, h, "advertise", 30) for h in (0, 2, 4)] + [row(14, h, "withdraw", 200) for h in (1, 3)]
        with tempfile.TemporaryDirectory() as tmp, warnings.catch_warnings():
            warnings.simplefilter("error")
            f = graph.draw(rows, 7, Path(tmp) / "g.png", anomalies=[self.anomaly()])
        self.addCleanup(plt.close, f)
        legends = [[t.get_text() for t in ax.get_legend().get_texts()] for ax in f.axes[:2]]
        self.assertTrue(any(t == graph.ANOMALY_LABEL for t in legends[0]))           # advertise panel
        self.assertFalse(any(t == graph.ANOMALY_LABEL for t in legends[1]))          # not the withdraw panel
    def test_one_legend_entry_for_all_kinds_and_no_reason_in_the_graph(self):
        rows = [row(14, h, "advertise", 30) for h in (0, 2, 4)] + [row(14, h, "withdraw", 200) for h in (1, 3)]
        an = [self.anomaly(14, kind="announced-before-t0"), self.anomaly(15, kind="partly-announced-before-t0")]
        with tempfile.TemporaryDirectory() as tmp, warnings.catch_warnings():
            warnings.simplefilter("error")
            f = graph.draw(rows, 7, Path(tmp) / "g.png", anomalies=an)
        self.addCleanup(plt.close, f)
        texts = [t.get_text() for t in f.axes[0].get_legend().get_texts()]
        self.assertEqual(texts.count(graph.ANOMALY_LABEL), 1)
        self.assertFalse(any("before the API call" in t for t in texts))

    def test_daily_graph_shows_not_measured_events_hatched(self):
        now = datetime.now(timezone.utc)
        rows = [{"time": now.replace(hour=h, minute=0, second=0, microsecond=0) - timedelta(days=1), "action": "advertise", "peers": 330,
                 "min": 1.0, "p5": 2.0, "median": 30.0, "p95": 80.0, "max": 99.0} for h in (0, 2, 4)]
        an = dict(self.anomaly(), time=now - timedelta(days=1))
        with tempfile.TemporaryDirectory() as tmp, warnings.catch_warnings():
            warnings.simplefilter("error")
            f = graph.draw_daily(rows, 30, Path(tmp) / "g.png", anomalies=[an])
        self.addCleanup(plt.close, f)
        self.assertTrue(any(p.get_hatch() for p in f.axes[2].patches))               # a hatched bar on top of the 3 events


if __name__ == "__main__":
    unittest.main()
