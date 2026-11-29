"""The orchestrator: per-trade diagnosis, cross-agent report, and the two
hand-off files (immigrants, shared lessons) that the agents absorb themselves."""
import json
import random
import tempfile
import unittest
from pathlib import Path

from crypto_agent import orchestrator as orch
from crypto_agent.agent import TradingAgent
from crypto_agent.config import Config
from crypto_agent.core.types import Candle, Trade
from crypto_agent.mission_control import runs_state
from crypto_agent.strategy.genome import seed_population

H = 3_600_000
RT = 0.003  # default 10 bps fee + 5 bps slippage, both sides


def _cfg(d: Path) -> Config:
    return Config(data_dir=str(d / "data"), timeframe="1h", start_cash=100.0, min_notional=1.0,
                  population_size=10, elite_count=2, evolve_every_steps=0,
                  consolidate_every_steps=0, history_bars=600, oos_bars=200, allow_short=True)


def _make_agent(root: Path, name: str, trades, champion_oos=None):
    d = root / name
    d.mkdir()
    (d / "config.json").write_text(json.dumps({"timeframe": "1h", "start_cash": 100.0}))
    agent = TradingAgent(_cfg(d))
    b1 = agent.brain.b1
    for k, (side, pnl_pct, reason, hi, lo) in enumerate(trades):
        t0 = 1_000 * H + k * 10 * H
        b1.save_candles("BTC/USDT", "1h", [
            Candle(t0, 100, 100.2, 99.8, 100, 1),          # entry bar: must be ignored
            Candle(t0 + H, 100, hi, lo, 100, 1),
            Candle(t0 + 2 * H, 100, 100.1, 99.9, 100, 1),
        ])
        exit_price = 100 * (1 + pnl_pct) if side == "long" else 100 * (1 - pnl_pct)
        b1.record_trade(Trade("BTC/USDT", side, 1.0, t0, 100.0, t0 + 2 * H, exit_price,
                              pnl_pct * 100, pnl_pct, 0.1, "score 0.4 led by trend", reason,
                              "g1", "trend_up"))
    if champion_oos is not None:
        g = seed_population(random.Random(99), 12, True)[-1]   # not one of the shared archetypes
        b1.save_genome(g.id, 3, g.to_dict(), 0.4, champion_oos, {}, status="champion")
    agent.close()
    return d


class TestDiagnose(unittest.TestCase):
    def t(self, pnl, reason, mfe):
        return orch.diagnose({"pnl_pct": pnl, "reason_close": reason, "mfe": mfe}, RT)

    def test_labels(self):
        self.assertEqual(self.t(0.02, "take_profit", 0.025), "alvo atingido")
        self.assertEqual(self.t(0.01, "trailing_stop", 0.02), "trailing guardou o lucro")
        self.assertEqual(self.t(-0.001, "signal_flip", 0.004), "as taxas comeram um ganho pequeno")
        self.assertEqual(self.t(-0.01, "stop_loss", 0.03), "estava a ganhar e devolveu")
        self.assertEqual(self.t(-0.01, "stop_loss", 0.001), "errado desde o início")
        self.assertEqual(self.t(-0.01, "time_stop", 0.0035), "não andou (saiu por tempo)")


class TestOrchestrator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # winner: 10 long take-profits, a champion with a positive hold-out
        self.win = _make_agent(self.root, "1h", [("long", 0.02, "take_profit", 102.5, 99.5)] * 10,
                               champion_oos=0.5)
        # loser: 12 longs that were +3% at best and closed -1%
        self.lose = _make_agent(self.root, "5m", [("long", -0.01, "stop_loss", 103.0, 98.9)] * 12,
                                champion_oos=-0.2)

    def tearDown(self):
        self.tmp.cleanup()

    def test_report_explains_losses_and_shares_knowledge(self):
        r = orch.run_once(self.root)
        self.assertEqual(r["totals"]["n"], 22)
        self.assertEqual(r["why_losing"], {"estava a ganhar e devolveu": 1.0})
        self.assertEqual(r["why_winning"], {"alvo atingido": 1.0})
        self.assertEqual(r["gave_back"]["n"], 12)
        self.assertAlmostEqual(r["gave_back"]["avg_mfe_pct"], 3.0, places=3)   # entry bar excluded
        self.assertAlmostEqual(r["winners_capture"], 0.02 / 0.025, places=3)
        self.assertTrue(any("estiveram a ganhar" in a["text"] for a in r["advice"]))
        out = self.root / orch.OUT_DIR
        self.assertTrue((out / "report.json").exists())
        self.assertIn("Porque perde", (out / "relatorio.md").read_text(encoding="utf-8"))

        # The proven champion goes to the loser, never the other way round.
        imm = json.loads((self.lose / "data" / orch.IMMIGRANTS_FILE).read_text())
        self.assertEqual([i["from"] for i in imm], ["1h"])
        self.assertFalse((self.win / "data" / orch.IMMIGRANTS_FILE).exists())

        lessons = json.loads((self.win / "data" / orch.LESSONS_FILE).read_text())
        kinds = sorted(l["kind"] for l in lessons)
        self.assertEqual(kinds, ["reflection", "regime"])
        regime = next(l for l in lessons if l["kind"] == "regime")
        self.assertEqual(regime["meta"]["samples"], 22)
        self.assertEqual(regime["meta"]["side"], "long")

    def test_no_resend_without_new_evidence(self):
        orch.run_once(self.root)
        for d in (self.win, self.lose):
            for f in (orch.IMMIGRANTS_FILE, orch.LESSONS_FILE):
                (d / "data" / f).unlink(missing_ok=True)
        r = orch.run_once(self.root)
        for d in (self.win, self.lose):
            self.assertFalse((d / "data" / orch.LESSONS_FILE).exists())
            self.assertFalse((d / "data" / orch.IMMIGRANTS_FILE).exists())
        self.assertEqual(r["shared"]["5m"], {"immigrants": [], "lessons": 0})

    def test_report_only_mode_drops_nothing(self):
        orch.run_once(self.root, share=False)
        self.assertFalse((self.lose / "data" / orch.IMMIGRANTS_FILE).exists())
        self.assertFalse((self.win / "data" / orch.LESSONS_FILE).exists())

    def test_agents_absorb_the_drops(self):
        orch.run_once(self.root)
        agent = TradingAgent(_cfg(self.lose))
        try:
            pop = agent.engine.load_population()
            elites = [g.id for g in pop[: agent.cfg.elite_count]]
            pop = agent.engine.absorb_immigrants(pop)
            self.assertEqual(len(pop), agent.cfg.population_size)
            self.assertEqual([g.id for g in pop[: agent.cfg.elite_count]], elites)
            self.assertIn("immigrant:1h", [g.origin for g in pop])
            reloaded = [g.origin for g in agent.engine.load_population()]
            self.assertEqual(reloaded.index("immigrant:1h"), 8)   # took the tail slot; persisted
            data = self.lose / "data"
            self.assertFalse((data / orch.IMMIGRANTS_FILE).exists())
            self.assertTrue((data / "immigrants.consumed").exists())

            learned = agent._absorb_shared_lessons()
            self.assertEqual(len(learned), 2)
            self.assertFalse((data / orch.LESSONS_FILE).exists())
            hits = agent.brain.b2.recall("long BTC/USDT in regime 'trend_up' on 'score'", k=5,
                                         kind="regime", reinforce=False)
            self.assertTrue(any(h.meta.get("source") == "orchestrator" for h in hits))
            self.assertEqual(agent._absorb_shared_lessons(), [])   # consumed once
        finally:
            agent.close()

    def test_garbage_drop_files_are_ignored(self):
        data = self.lose / "data"
        (data / orch.IMMIGRANTS_FILE).write_text("{not json")
        (data / orch.LESSONS_FILE).write_text('[{"text": ""}, 5]')
        agent = TradingAgent(_cfg(self.lose))
        try:
            pop = agent.engine.load_population()
            self.assertEqual(agent.engine.absorb_immigrants(pop), pop)
            self.assertEqual(agent._absorb_shared_lessons(), [])
        finally:
            agent.close()

    def test_too_few_trades_says_so(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _make_agent(root, "1m", [("short", 0.01, "take_profit", 100.5, 98.5)] * 3)
            r = orch.run_once(root)
            self.assertEqual(len(r["advice"]), 1)
            self.assertIn("preciso de pelo menos", r["advice"][0]["text"])
            self.assertAlmostEqual(r["recent"][0]["mfe"], 0.015, places=6)   # short: from the low
        finally:
            tmp.cleanup()

    def test_mission_control_shows_report_and_skips_folder(self):
        orch.run_once(self.root)
        s = runs_state(self.root)
        self.assertEqual(sorted(a["name"] for a in s["agents"]), ["1h", "5m"])
        self.assertEqual(s["orchestrator"]["totals"]["n"], 22)


if __name__ == "__main__":
    unittest.main()


class TestRiskVetoKeepsItsReason(unittest.TestCase):
    def test_reason_recorded(self):
        from crypto_agent.core.types import Signal
        from crypto_agent.strategy import rules
        from tests.test_overnight_fixes import gbm
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=tmp, evolve_every_steps=0, consolidate_every_steps=0,
                         population_size=6, elite_count=2, max_open_positions=1)
            agent = TradingAgent(cfg)
            try:
                genome = agent.champion
                candles = gbm(600, 0.01, seed=1)
                frame = rules.compute_frame(genome, candles)
                sig = Signal(1, 0.9, "long test", {"score": 0.9}, "uptrend_mid_vol")
                res = agent._consider_entry(cfg.symbol, genome, frame, len(candles) - 1, sig,
                                            10_000.0, open_positions=1)
                self.assertEqual(res.action, "veto:risk")
                row = agent.brain.b1._conn.execute(
                    "SELECT reason FROM decisions WHERE action='veto:risk'").fetchone()
                self.assertTrue(row[0].startswith("already holding 1 positions"), row[0])
                self.assertIn("long test", row[0])
            finally:
                agent.close()


class TestChampionTrackRecord(unittest.TestCase):
    def test_live_record_next_to_hold_out(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _make_agent(root, "1h", [("long", 0.02, "take_profit", 102.5, 99.5)] * 3, champion_oos=0.5)
            r = orch.run_once(root)
            champs = r["champions"]["1h"]
            self.assertEqual(len(champs), 1)
            self.assertEqual(champs[0]["live_n"], 0)     # trades in the fixture belong to genome "g1"
            self.assertIn("Ainda nenhum campeão", r["evolution"]["text"])
        finally:
            tmp.cleanup()

    def test_verdict_flags_overfitting(self):
        mk = lambda avg: {"champions": [{"id": "x", "generation": 3, "oos": 0.4, "status": "retired",
                                         "since": 0, "live_n": 12, "live_avg_pct": avg, "live_win_rate": 0.4}]}
        bad = orch.evolution_verdict([mk(-0.2), mk(-0.1), mk(0.3)])
        self.assertEqual((bad["judged"], bad["held_live"]), (3, 1))
        self.assertIn("sobreajuste", bad["text"])
        good = orch.evolution_verdict([mk(0.2), mk(0.1)])
        self.assertIn("a escolher bem", good["text"])


class TestMemecoinAgentIsolated(unittest.TestCase):
    def test_sniper_reported_but_never_shared(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            ex = _make_agent(root, "1h", [("long", -0.01, "stop_loss", 103.0, 98.9)] * 12, champion_oos=-0.1)
            pump = _make_agent(root, "pump", [("long", 0.05, "take_profit", 106, 99)] * 10, champion_oos=0.9)
            cfg = json.loads((pump / "config.json").read_text())
            cfg["kind"] = "memecoin"
            (pump / "config.json").write_text(json.dumps(cfg))
            r = orch.run_once(root)
            self.assertEqual(r["totals"]["n"], 22)                         # in the report
            self.assertNotIn("pump", r["shared"])                          # nothing dropped there
            self.assertFalse((pump / "data" / orch.LESSONS_FILE).exists())
            self.assertFalse((ex / "data" / orch.IMMIGRANTS_FILE).exists())  # its rules are no genome
        finally:
            tmp.cleanup()
