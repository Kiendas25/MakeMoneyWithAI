"""Meta-filter: pure-Python tree evaluation, backtest hook, live veto, config."""
import json
import random
import tempfile
import unittest
from pathlib import Path

from crypto_agent.config import Config
from crypto_agent.strategy import backtest, metafilter, rules
from crypto_agent.strategy.genome import Genome
from crypto_agent.strategy.metafilter import FEATURES, MetaFilter, entry_features
from tests.test_overnight_fixes import gbm


def stump_spec(feature, cut, left, right, threshold, kind="regression", base=0.0):
    """One tree, one split: x[feature] <= cut -> left value, else right value."""
    return {"kind": kind, "features": list(FEATURES), "base_score": base,
            "threshold": threshold,
            "trees": [{"f": [FEATURES.index(feature), -1, -1], "t": [cut, 0.0, 0.0],
                       "l": [1, -1, -1], "r": [2, -1, -1], "v": [0.0, left, right]}]}


class TestEvaluation(unittest.TestCase):
    def test_regression_tree_routes_and_sums(self):
        mf = MetaFilter(stump_spec("ret_24", 0.0, -0.01, 0.02, threshold=0.0, base=0.001))
        self.assertAlmostEqual(mf.score({"ret_24": -0.5}), -0.009)
        self.assertAlmostEqual(mf.score({"ret_24": 0.5}), 0.021)
        self.assertFalse(mf.allows({"ret_24": -0.5}))
        self.assertTrue(mf.allows({"ret_24": 0.5}))

    def test_classifier_returns_probability(self):
        mf = MetaFilter(stump_spec("vol", 1.0, -2.0, 2.0, threshold=0.5, kind="classifier"))
        self.assertLess(mf.score({"vol": 0.0}), 0.5)
        self.assertGreater(mf.score({"vol": 5.0}), 0.5)

    def test_feature_set_mismatch_is_refused(self):
        spec = stump_spec("vol", 1.0, 0.0, 0.0, 0.0)
        spec["features"] = spec["features"][:-1]
        with self.assertRaises(ValueError):
            MetaFilter(spec)

    def test_features_use_nothing_after_the_entry_bar(self):
        genome = Genome.random(random.Random(4))
        candles = gbm(900, 0.01, seed=2)
        frame = rules.compute_frame(genome, candles)
        i = 700
        sig = rules.signal_at(genome, frame, i)
        before = entry_features(genome, frame, i, sig)
        # rewrite the future: features at bar i must not change
        future = candles[:i + 1] + gbm(199, 0.05, seed=99, start=candles[i].close)
        frame2 = rules.compute_frame(genome, future)
        after = entry_features(genome, frame2, i, rules.signal_at(genome, frame2, i))
        for k in FEATURES:
            self.assertAlmostEqual(before[k], after[k], places=9, msg=k)


class TestIntegration(unittest.TestCase):
    def test_backtest_hook_that_refuses_everything_trades_nothing(self):
        cfg = Config()
        genome = Genome.random(random.Random(5))
        genome.genes["entry_threshold"] = 0.08
        candles = gbm(1500, 0.01, seed=3)
        base = backtest.simulate(genome, candles, cfg)
        none = backtest.simulate(genome, candles, cfg, entry_hook=lambda *a: False)
        self.assertGreater(base.metrics.trades, 0)
        self.assertEqual(none.metrics.trades, 0)

    def test_config_path_loads_and_missing_file_is_loud(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "mf.json"
            p.write_text(json.dumps(stump_spec("vol", 1.0, 0.0, 0.0, 0.0)))
            self.assertIsNotNone(metafilter.from_config(Config(metafilter_path=str(p))))
            self.assertIsNone(metafilter.from_config(Config()))
            with self.assertRaises(FileNotFoundError):
                metafilter.from_config(Config(metafilter_path=str(Path(tmp) / "nope.json")))

    def test_shipped_model_loads_and_matches_feature_set(self):
        shipped = Path(__file__).resolve().parents[1] / "models" / "metafilter_1h.json"
        mf = MetaFilter.load(shipped)
        self.assertEqual(mf.kind, "regression")
        self.assertIn("test_new_genomes", mf.spec["validation"])

    def test_agent_vetoes_with_a_blocking_filter(self):
        from crypto_agent.agent import TradingAgent
        from crypto_agent.core.types import Signal
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "block.json"
            p.write_text(json.dumps(stump_spec("vol", 1.0, -1.0, -1.0, threshold=0.0)))
            cfg = Config(data_dir=tmp, metafilter_path=str(p), evolve_every_steps=0,
                         consolidate_every_steps=0, population_size=6, elite_count=2)
            agent = TradingAgent(cfg)
            try:
                genome = agent.champion
                candles = gbm(600, 0.01, seed=1)
                frame = rules.compute_frame(genome, candles)
                sig = Signal(1, 0.9, "long test", {"score": 0.9}, "uptrend_mid_vol")
                res = agent._consider_entry(cfg.symbol, genome, frame, len(candles) - 1, sig, 10_000.0)
                self.assertEqual(res.action, "veto:metafilter")
            finally:
                agent.close()


if __name__ == "__main__":
    unittest.main()


class TestShortsPassThrough(unittest.TestCase):
    def test_long_only_model_does_not_judge_shorts(self):
        mf = MetaFilter(stump_spec("vol", 1.0, -1.0, -1.0, threshold=0.0))
        self.assertFalse(mf.allows({"direction": 1.0}))
        self.assertTrue(mf.allows({"direction": -1.0}))
        spec = stump_spec("vol", 1.0, -1.0, -1.0, threshold=0.0)
        spec["trained_on_shorts"] = True
        self.assertFalse(MetaFilter(spec).allows({"direction": -1.0}))
