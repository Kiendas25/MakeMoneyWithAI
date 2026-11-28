"""Regression tests for the overnight audit fixes.

1. Regime labels must be timeframe-independent. The old absolute cut-offs
   labelled ~95% of real BTC 1h bars 'range_low_vol'.
2. Walk-forward hold-outs must be traded from their first bar, using the bars
   before them as indicator context only.
"""
import math
import random
import unittest
from collections import Counter

from crypto_agent.config import Config
from crypto_agent.core.types import Candle
from crypto_agent.strategy import backtest, rules
from crypto_agent.strategy.genome import Genome


def gbm(n, bar_vol, drift=0.0, seed=3, start=100.0, step_ms=3_600_000):
    """Random walk with a fixed per-bar volatility (and optional drift)."""
    rng = random.Random(seed)
    price, out = start, []
    for i in range(n):
        r = rng.gauss(drift, bar_vol)
        o = price
        c = price * math.exp(r)
        hi = max(o, c) * (1 + abs(rng.gauss(0, bar_vol / 3)))
        lo = min(o, c) * (1 - abs(rng.gauss(0, bar_vol / 3)))
        out.append(Candle(i * step_ms, o, hi, lo, c, 1000.0))
        price = c
    return out


class RegimeIsScaleFree(unittest.TestCase):
    def setUp(self):
        self.genome = Genome.random(random.Random(1))

    def dist(self, candles):
        frame = rules.compute_frame(self.genome, candles)
        labels = [rules.regime_at(frame, i) for i in range(frame.warmup + 60, len(candles))]
        return Counter(labels), len(labels)

    def test_hourly_like_noise_is_not_one_constant_label(self):
        # 0.6% per bar is a typical BTC 1h volatility; the old thresholds
        # called almost all of this 'range_low_vol'.
        counts, total = self.dist(gbm(3000, 0.006))
        top_share = counts.most_common(1)[0][1] / total
        self.assertLess(top_share, 0.8, counts)
        self.assertGreater(sum(v for k, v in counts.items() if k.endswith("high_vol")), 0)
        self.assertGreater(sum(v for k, v in counts.items() if k.endswith("low_vol")), 0)

    def test_same_shape_at_different_scales_gets_similar_labels(self):
        small, n1 = self.dist(gbm(3000, 0.004, seed=9))
        big, n2 = self.dist(gbm(3000, 0.04, seed=9))
        for key in ("range", "uptrend", "downtrend"):
            a = sum(v for k, v in small.items() if k.startswith(key)) / n1
            b = sum(v for k, v in big.items() if k.startswith(key)) / n2
            self.assertAlmostEqual(a, b, delta=0.08, msg=key)

    def test_strong_drift_reads_as_uptrend(self):
        counts, total = self.dist(gbm(2000, 0.004, drift=0.003, seed=5))
        up = sum(v for k, v in counts.items() if k.startswith("uptrend"))
        self.assertGreater(up / total, 0.5, counts)


class HoldOutIsTradedFromItsFirstBar(unittest.TestCase):
    def test_trade_from_skips_context_bars(self):
        cfg = Config()
        genome = Genome.random(random.Random(2))
        candles = gbm(800, 0.01, seed=4)
        res = backtest.simulate(genome, candles, cfg, trade_from=500)
        self.assertEqual(len(res.equity_curve), len(candles) - 500)
        for t in res.trades:
            self.assertGreaterEqual(t.entry_ts, candles[500].ts)

    def test_slow_genome_gets_a_full_hold_out(self):
        cfg = Config(history_bars=1500, oos_bars=400, walk_forward_folds=3)
        genome = Genome.random(random.Random(3))
        genome.genes["ema_slow"] = 220  # slowest allowed: worst case for warm-up
        candles = gbm(1500, 0.01, seed=6)
        wf = backtest.walk_forward(genome, candles, cfg)
        for fold in wf.folds:
            hold_len = fold.hold_range[1] - fold.hold_range[0]
            # every hold-out bar is evaluated, none lost to warm-up
            self.assertEqual(len(fold.hold_out.equity_curve), hold_len)

    def test_context_never_comes_from_inside_the_hold_out(self):
        cfg = Config(history_bars=1500, oos_bars=400, walk_forward_folds=3)
        genome = Genome.random(random.Random(7))
        candles = gbm(1500, 0.01, seed=8)
        wf = backtest.walk_forward(genome, candles, cfg)
        for fold in wf.folds:
            start, end = fold.hold_range
            for t in fold.hold_out.trades:
                self.assertGreaterEqual(t.entry_ts, candles[start].ts)
                self.assertLessEqual(t.exit_ts, candles[end - 1].ts)


if __name__ == "__main__":
    unittest.main()


class ProbeEntries(unittest.TestCase):
    def frame_with_score(self, genome, candles):
        return rules.compute_frame(genome, candles)

    def test_probes_are_off_for_genomes_without_the_genes(self):
        g = Genome.random(random.Random(1))
        for k in ("probe_frac", "probe_size", "probe_tp"):
            g.genes.pop(k, None)
        candles = gbm(900, 0.01, seed=3)
        frame = rules.compute_frame(g, candles)
        for i in range(frame.warmup, len(candles)):
            self.assertFalse(rules.is_probe(rules.signal_at(g, frame, i)))

    def test_probe_opens_below_threshold_with_nearer_target_and_smaller_size(self):
        g = Genome.random(random.Random(2))
        g.genes.update(entry_threshold=0.8, probe_frac=0.3, probe_size=0.4, probe_tp=0.5,
                       allow_short=False, tp_atr_mult=10.0, max_vol=0.15)
        candles = gbm(1500, 0.01, drift=0.001, seed=4)
        frame = rules.compute_frame(g, candles)
        probes = [i for i in range(frame.warmup, len(candles))
                  if rules.is_probe(rules.signal_at(g, frame, i))]
        self.assertTrue(probes)
        i = probes[0]
        sig = rules.signal_at(g, frame, i)
        self.assertTrue(0 < sig.score < 0.8)
        self.assertEqual(sig.direction, 1)
        _, full = rules.initial_stops(g, frame, i, 100.0, 1)
        _, near = rules.initial_stops(g, frame, i, 100.0, 1, probe=True)
        self.assertAlmostEqual(near - 100.0, (full - 100.0) * 0.5)
        self.assertAlmostEqual(rules.probe_size_mult(g, sig), 0.4)

    def test_probe_must_clear_the_cost_floor(self):
        g = Genome.random(random.Random(3))
        g.genes.update(entry_threshold=0.8, probe_frac=0.3, probe_tp=0.3, tp_atr_mult=0.8,
                       allow_short=False, max_vol=0.15)
        candles = gbm(1500, 0.002, drift=0.0003, seed=5)
        frame = rules.compute_frame(g, candles, min_edge=0.01)
        for i in range(frame.warmup, len(candles)):
            self.assertFalse(rules.is_probe(rules.signal_at(g, frame, i)))


class AgentLock(unittest.TestCase):
    def test_second_holder_refused_released_lock_reusable(self):
        import tempfile
        from pathlib import Path
        from crypto_agent.agent import _AgentLock
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent.lock"
            first = _AgentLock(path).acquire()
            with self.assertRaises(RuntimeError):
                _AgentLock(path).acquire()
            first.release()
            _AgentLock(path).acquire().release()

    def test_stale_file_from_a_killed_agent_does_not_block(self):
        # A killed agent leaves its file behind with a PID that the OS may have
        # handed to another process. Only a live OS lock may block.
        import os
        import tempfile
        from pathlib import Path
        from crypto_agent.agent import _AgentLock
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent.lock"
            path.write_text(str(os.getpid()))  # "alive" PID, but nobody holds the lock
            _AgentLock(path).acquire().release()

    def test_killed_holder_process_releases_the_lock(self):
        import subprocess
        import sys
        import tempfile
        import time
        from pathlib import Path
        from crypto_agent.agent import _AgentLock
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent.lock"
            code = ("import sys,time; sys.path.insert(0, r'%s'); from pathlib import Path; "
                    "from crypto_agent.agent import _AgentLock; held = _AgentLock(Path(r'%s')).acquire(); "
                    "print('held', flush=True); time.sleep(60)") % (root, path)
            p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(p.stdout.readline().strip(), "held")
                with self.assertRaises(RuntimeError):
                    _AgentLock(path).acquire()
                p.kill()
                p.wait(10)
                time.sleep(0.2)
                _AgentLock(path).acquire().release()  # the kernel let go when it died
            finally:
                if p.poll() is None:
                    p.kill()
