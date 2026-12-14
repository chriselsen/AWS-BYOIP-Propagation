import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import graph  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
