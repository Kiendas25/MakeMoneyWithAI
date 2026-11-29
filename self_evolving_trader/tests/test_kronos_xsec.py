"""research/kronos_xsec.py helpers (skipped when numpy is absent)."""
import sys
import unittest
from pathlib import Path

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research"))


@unittest.skipIf(np is None, "numpy not installed")
class TestXsec(unittest.TestCase):
    def test_topk_dropn_replaces_at_most_n(self):
        from kronos_xsec import topk_dropn
        self.assertEqual(topk_dropn([], list("abcdef"), 3, 1), list("abc"))
        new = topk_dropn(list("abc"), list("defabc"), 3, 1)    # all three fell out of the top
        self.assertEqual(len(new), 3)
        self.assertEqual(len(set(new) - set("abc")), 1)          # only one replaced
        self.assertEqual(topk_dropn(list("abc"), list("bacdef"), 3, 2), list("bac"))

    def test_rank_ic(self):
        from kronos_xsec import rank_ic
        x = np.arange(10.0)
        self.assertAlmostEqual(rank_ic(x, x * 2), 1.0)
        self.assertAlmostEqual(rank_ic(x, -x), -1.0)


if __name__ == "__main__":
    unittest.main()
