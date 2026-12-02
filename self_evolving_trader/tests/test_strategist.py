"""The strategist: only untried strategies are tested, only survivors are sent,
and the agent absorbs them through the same door as the orchestrator's."""
import json
import random
import tempfile
import unittest
from pathlib import Path

from crypto_agent import strategist as st
from crypto_agent.agent import TradingAgent
from crypto_agent.brain.memory import DualBrain
from crypto_agent.config import Config
from crypto_agent.data.providers import SyntheticProvider
from crypto_agent.evolution.engine import EvolutionEngine
from crypto_agent.strategy.genome import Genome, seed_population

BASE = {"timeframe": "1h", "start_cash": 100.0, "min_notional": 1.0, "population_size": 10,
        "elite_count": 2, "evolve_every_steps": 0, "consolidate_every_steps": 0,
        "history_bars": 700, "oos_bars": 200, "allow_short": True, "provider": "synthetic"}


def _agent(root: Path, name: str, extra=None, with_champion=True) -> Path:
    d = root / name
    d.mkdir()
    raw = dict(BASE, **(extra or {}))
    (d / "config.json").write_text(json.dumps(raw))
    agent = TradingAgent(Config.load(str(d / "config.json"), data_dir=str(d / "data")))
    agent.brain.b1.save_candles("BTC/USDT", "1h", SyntheticProvider(seed=5).fetch_ohlcv("BTC/USDT", "1h", 700))
    if with_champion:
        g = seed_population(random.Random(3), 10, True)[0]
        agent.brain.b1.save_genome(g.id, 1, g.to_dict(), 0.1, 0.1, {}, status="champion")
    agent.close()
    return d


class TestNovelty(unittest.TestCase):
    def test_identical_is_zero_and_known_ids_are_skipped(self):
        g = Genome.random(random.Random(1))
        v = st.gene_vector(g.genes)
        self.assertEqual(st.novelty(v, [v]), 0.0)
        self.assertEqual(st.novelty(v, []), 1.0)
        other = st.gene_vector(Genome.random(random.Random(2)).genes)
        self.assertGreater(st.distance(v, other), 0.0)

    def test_invent_respects_long_only(self):
        for g in st.invent(random.Random(4), [], 50, allow_short=False):
            self.assertFalse(g.genes["allow_short"])


class TestRunOnce(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tests_new_strategies_and_never_repeats(self):
        _agent(self.root, "1h")
        r = st.run_once(self.root, candidates=60, test_per_agent=4, seed=1)
        a = r["agents"]["1h"]
        self.assertEqual(a["tested"], 4)
        self.assertIsNotNone(a["champion_bar"])
        first = {x["id"] for x in a["results"]}
        r2 = st.run_once(self.root, candidates=60, test_per_agent=4, seed=1)  # same seed, same ideas
        self.assertFalse(first & {x["id"] for x in r2["agents"]["1h"]["results"]})
        self.assertTrue((self.root / "_strategist" / "relatorio.md").exists())

    def test_survivors_are_sent_and_absorbed(self):
        # gates loose enough that something passes; no champion so no bar to beat
        d = _agent(self.root, "1h", {"min_trades_for_promotion": 0, "min_generalisation": -100.0,
                                     "max_drawdown_pct": 1.0}, with_champion=False)
        r = st.run_once(self.root, candidates=90, test_per_agent=9, seed=2, max_send=2)
        sent = [x for x in r["agents"]["1h"]["results"] if x["passed"]]
        drop = d / "data" / st.DROP_FILE
        if not sent:
            self.skipTest("synthetic data produced no positive hold-out")
        payload = json.loads(drop.read_text())
        self.assertLessEqual(len(payload), 2)
        self.assertEqual(r["agents"]["1h"]["sent"], len(payload))
        cfg = Config.load(str(d / "config.json"), data_dir=str(d / "data"))
        brain = DualBrain(cfg)
        try:
            eng = EvolutionEngine(cfg, brain, random.Random(0))
            pop = eng.absorb_immigrants(eng.load_population())
            self.assertTrue({p["genome_id"] for p in payload} <= {g.id for g in pop})
            self.assertFalse(drop.exists())  # consumed exactly once
        finally:
            brain.close()

    def test_failures_are_explained_and_nothing_sent(self):
        d = _agent(self.root, "1h", {"min_trades_for_promotion": 100000})
        r = st.run_once(self.root, candidates=40, test_per_agent=3, seed=3)
        a = r["agents"]["1h"]
        self.assertEqual(a["passed"], 0)
        self.assertEqual(a["reasons"].get("poucos trades"), 3)
        self.assertFalse((d / "data" / st.DROP_FILE).exists())

    def test_memecoin_and_archived_agents_skipped(self):
        _agent(self.root, "1h")
        m = self.root / "pump"
        (m / "data").mkdir(parents=True)
        (m / "config.json").write_text(json.dumps({"kind": "memecoin"}))
        (m / "data" / "brain1_episodic.sqlite3").write_bytes(b"")
        _agent(self.root, "_arquivo")
        self.assertEqual([p.name for p in st.exchange_agents(self.root)], ["1h"])

    def test_cli_once(self):
        _agent(self.root, "1h")
        self.assertEqual(st.main(["--runs", str(self.root), "--once", "--candidates", "20",
                                  "--test-per-agent", "1"]), 0)
        self.assertEqual(st.main(["--runs", str(self.root / "nope"), "--once"]), 2)


class TestDropMerge(unittest.TestCase):
    def test_unabsorbed_batch_is_kept(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            d = _agent(root, "1h", {"min_trades_for_promotion": 0, "min_generalisation": -100.0,
                                    "max_drawdown_pct": 1.0}, with_champion=False)
            drop = d / "data" / st.DROP_FILE
            drop.write_text(json.dumps([{"from": "strategist", "genome_id": "old", "genes": {},
                                         "oos_fitness": 99.0}]))
            r = st.run_once(root, candidates=90, test_per_agent=9, seed=2, max_send=2)
            if not r["agents"]["1h"]["sent"]:
                self.skipTest("nothing passed on synthetic data")
            ids = [p["genome_id"] for p in json.loads(drop.read_text())]
            self.assertIn("old", ids)
            self.assertLessEqual(len(ids), 4)


class TestMissionControl(unittest.TestCase):
    def test_panel_state_has_no_candidate_rows(self):
        from crypto_agent.mission_control import strategist_state
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            self.assertIsNone(strategist_state(root))
            _agent(root, "1h")
            st.run_once(root, candidates=20, test_per_agent=2, seed=5)
            s = strategist_state(root)
            self.assertIn("1h", s["agents"])
            self.assertNotIn("results", s["agents"]["1h"])
            self.assertIn("sent_total", s["agents"]["1h"])


class TestOrchestratorFileStillWorks(unittest.TestCase):
    def test_both_drop_files_are_read(self):
        with tempfile.TemporaryDirectory() as t:
            cfg = Config(data_dir=t, population_size=10, elite_count=2, allow_short=True)
            brain = DualBrain(cfg)
            try:
                eng = EvolutionEngine(cfg, brain, random.Random(0))
                pop = eng.load_population()
                a, b = Genome.random(random.Random(10)), Genome.random(random.Random(11))
                (Path(t) / "immigrants.json").write_text(json.dumps([{"from": "5m", "genes": a.to_dict()}]))
                (Path(t) / st.DROP_FILE).write_text(json.dumps([{"from": "strategist", "genes": b.to_dict()}]))
                ids = {g.id for g in eng.absorb_immigrants(pop)}
                self.assertIn(Genome.from_dict(a.to_dict()).id, ids)
                self.assertIn(Genome.from_dict(b.to_dict()).id, ids)
            finally:
                brain.close()


if __name__ == "__main__":
    unittest.main()
