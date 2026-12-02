"""Regressions for bugs found in the project-wide audit (2026-11-28)."""
import tempfile
import unittest
from pathlib import Path

from crypto_agent.agent import TradingAgent, _AgentLock
from crypto_agent.core.types import Position
from tests.test_invariants import STEP_MS, first_ts, make_config


class TestMissingQuoteDoesNotFakeABust(unittest.TestCase):
    """A symbol whose fetch fails (Binance answered HTTP 500 in the live logs)
    used to be marked at price 0: a long position vanished from equity, the
    drawdown kill switch fired and paper mode booked a 'bust' that never
    happened. A held symbol with no fresh quote must be marked at its last
    known close instead."""

    def test_failed_fetch_keeps_position_marked(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp, paper_auto_reset=True, start_cash=100.0, min_notional=1.0)
            agent = TradingAgent(cfg)
            try:
                now = first_ts(cfg.seed) + 400 * STEP_MS
                agent.cycle(now_ms=now)                       # stores candles for both markets
                price = agent.brain.b1.load_candles("ETH/USDT", "1h", 1)[-1].close
                qty = 60.0 / price                            # 60% of the book in ETH
                agent.broker.market_order("buy", qty, price, now, "ETH/USDT")
                agent.brain.b1.save_position("ETH/USDT", Position(
                    symbol="ETH/USDT", qty=qty, entry_price=price, entry_ts=now,
                    stop=price * 0.5, take_profit=price * 2, genome_id="g", regime="x"))
                before = agent.broker.equity({"ETH/USDT": price})

                real = agent.closed_candles
                def flaky(now_ms=None, symbol=None):
                    if symbol == "ETH/USDT":
                        raise RuntimeError("HTTP Error 500: Internal Server Error")
                    return real(now_ms, symbol)
                agent.closed_candles = flaky
                cycle = agent.cycle(now_ms=now + STEP_MS)

                self.assertFalse(agent.risk.halted, agent.risk.state.get("halt_reason"))
                self.assertEqual(int(agent.brain.b1.get_state("paper.resets", 0) or 0), 0)
                self.assertAlmostEqual(cycle.equity, before, delta=before * 0.01)
                self.assertIn("ETH/USDT", agent.brain.b1.load_positions())
            finally:
                agent.close()


class TestLockFileIsNotUnlinked(unittest.TestCase):
    """Deleting the lock file on release lets a third process lock a *new*
    inode while a second still holds the old one: two agents, one brain."""

    def test_release_keeps_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent.lock"
            lock = _AgentLock(path).acquire()
            lock.release()
            self.assertTrue(path.exists())
            again = _AgentLock(path).acquire()   # the same file can be locked again
            again.release()


if __name__ == "__main__":
    unittest.main()


class TestEndlessRunDoesNotHoardCycles(unittest.TestCase):
    def test_memory_is_bounded_without_max_steps(self):
        from crypto_agent.agent import CycleResult
        with tempfile.TemporaryDirectory() as tmp:
            agent = TradingAgent(make_config(tmp, poll_seconds=0.0))
            try:
                n = {"i": 0}
                agent.cycle = lambda now_ms=None: CycleResult(0, 100.0, [])
                agent._install_signal_handlers = lambda: None

                def on_step(_c):
                    n["i"] += 1
                    if n["i"] >= 1200:
                        agent._stop = True
                out = agent.run(on_step=on_step)
                self.assertEqual(n["i"], 1200)
                self.assertLessEqual(len(out), 500)
                agent._stop = False
                self.assertEqual(len(agent.run(max_steps=3)), 3)  # bounded runs return everything
            finally:
                agent.close()


class TestCachedProviderTopsUp(unittest.TestCase):
    def test_second_fetch_only_asks_for_the_tail(self):
        import time as _t
        from crypto_agent.brain.hippocampus import Hippocampus
        from crypto_agent.core.types import Candle
        from crypto_agent.data.providers import CachedProvider

        step = 3_600_000
        now = int(_t.time() * 1000) // step * step

        class Inner:
            name = "fake"
            def __init__(self):
                self.asked = []
            def fetch_ohlcv(self, symbol, tf, limit):
                self.asked.append(limit)
                return [Candle(now - k * step, 1, 2, 0.5, 1.5, 1) for k in range(limit)][::-1]

        with tempfile.TemporaryDirectory() as tmp:
            store = Hippocampus(Path(tmp) / "b1.sqlite3")
            inner = Inner()
            prov = CachedProvider(inner, store)
            first = prov.fetch_ohlcv("BTC/USDT", "1h", 300)
            second = prov.fetch_ohlcv("BTC/USDT", "1h", 300)
            self.assertEqual(inner.asked[0], 300)          # cold cache: full window
            self.assertLessEqual(inner.asked[1], 5)        # warm cache: just the tail
            self.assertEqual(len(first), 300)
            self.assertEqual([c.ts for c in second], [c.ts for c in first])
            store.close()


class TestWhyNotTrading(unittest.TestCase):
    def test_buckets(self):
        from crypto_agent.orchestrator import decision_bucket as b
        self.assertEqual(b("open:long", "x"), "abriu trade")
        self.assertIsNone(b("hold", "x"))
        self.assertIsNone(b("close:stop_loss", "x"))
        self.assertEqual(b("veto:risk", "already holding 5 positions (cap 5) | long score"),
                         "limite de posições abertas")
        self.assertEqual(b("veto:risk", "would hold 104% of equity in one cluster | s"),
                         "limite de exposição (moedas correlacionadas)")
        self.assertEqual(b("veto:risk", "short score -0.4 vs 0.25"), "risco (motivo não registado)")
        self.assertEqual(b("flat", "target 0.21% below the 0.45% cost floor"), "alvo não paga as taxas")
        self.assertEqual(b("flat", "stand aside score +0.10 vs 0.25, led by trend"),
                         "sinal fraco (abaixo do limiar)")
        self.assertEqual(b("flat", None), "sem sinal")

    def test_shares_from_a_brain(self):
        import sqlite3
        from crypto_agent.orchestrator import why_not_trading
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE decisions (id INTEGER PRIMARY KEY, action TEXT, reason TEXT)")
        conn.executemany("INSERT INTO decisions(action, reason) VALUES (?,?)",
                         [("flat", "x cost floor")] * 3 + [("open:short", "s")] + [("hold", "h")] * 9)
        self.assertEqual(why_not_trading(conn), [["alvo não paga as taxas", 0.75, 3],
                                                 ["abriu trade", 0.25, 1]])
        conn.execute("DELETE FROM decisions")
        self.assertEqual(why_not_trading(conn), [])
        conn.close()


class TestOrchestratorCli(unittest.TestCase):
    def test_exit_codes(self):
        from crypto_agent.orchestrator import main
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(main(["--runs", str(Path(tmp) / "nope"), "--once"]), 2)
            self.assertEqual(main(["--runs", tmp, "--once"]), 0)       # empty folder is fine


class TestPaperRescale(unittest.TestCase):
    def test_book_scales_and_agent_reads_it(self):
        from crypto_agent.paper_rescale import rescale
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp, start_cash=100.0, min_notional=1.0)
            agent = TradingAgent(cfg)
            now = first_ts(cfg.seed) + 400 * STEP_MS
            agent.cycle(now_ms=now)
            price = agent.brain.b1.load_candles("ETH/USDT", "1h", 1)[-1].close
            qty = 20.0 / price
            agent.broker.market_order("buy", qty, price, now, "ETH/USDT")
            agent.brain.b1.save_position("ETH/USDT", Position(
                symbol="ETH/USDT", qty=qty, entry_price=price, entry_ts=now,
                stop=price * 0.5, take_profit=price * 2, genome_id="g", regime="x"))
            eq_before = agent.broker.equity({"ETH/USDT": price})
            held_before = agent.broker.holdings["ETH/USDT"]
            agent.close()

            db = Path(tmp) / "brain1_episodic.sqlite3"
            self.assertIn("x10", rescale(db, 100, 1000))
            self.assertIn("nothing done", rescale(db, 100, 1000))      # idempotent

            agent = TradingAgent(make_config(tmp, start_cash=1000.0, min_notional=1.0))
            try:
                self.assertAlmostEqual(agent.broker.equity({"ETH/USDT": price}), eq_before * 10, places=6)
                self.assertAlmostEqual(agent.brain.b1.load_positions()["ETH/USDT"].qty, qty * 10)
                self.assertAlmostEqual(agent.broker.holdings["ETH/USDT"], held_before * 10)
                self.assertAlmostEqual(agent.risk.state["peak_equity"] / 10, 100.0, delta=1.0)
                self.assertFalse(agent.risk.halted)
            finally:
                agent.close()


class TestFreshBookAfterBust(unittest.TestCase):
    def test_paper_reset_clears_cooldowns_and_daily_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = TradingAgent(make_config(tmp, paper_auto_reset=True))
            try:
                r = agent.risk
                r.state.update({"halted": True, "halt_reason": "max drawdown breached",
                                "cooldowns": {"BTC/USDT": 10 ** 15, "ETH/USDT": 10 ** 15},
                                "trades_today": 40})
                res = agent._maybe_paper_reset({}, first_ts(agent.cfg.seed))
                self.assertIsNotNone(res)
                self.assertFalse(r.halted)
                self.assertEqual(r.state["cooldowns"], {})
                self.assertEqual(r.state["trades_today"], 0)
            finally:
                agent.close()


class TestExploration(unittest.TestCase):
    def test_idle_champion_lets_an_evolved_alternative_trade_small(self):
        import random as _r
        from crypto_agent.core.types import Signal
        from crypto_agent.strategy import rules
        from crypto_agent.strategy.genome import Genome
        from tests.test_overnight_fixes import gbm
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(tmp, paper_explore=True, explore_slots=1, explore_size_mult=0.5,
                              allow_short=True, min_notional=1.0, start_cash=10_000.0)
            agent = TradingAgent(cfg)
            try:
                candles = gbm(700, 0.012, seed=5)
                rng = _r.Random(3)
                found = None
                for _ in range(200):
                    g = Genome.random(rng)
                    g = Genome.from_dict({**g.genes, "entry_threshold": 0.05, "allow_short": 1}, 4, "t")
                    fr = rules.compute_frame(g, candles, min_edge=rules.min_edge_for(cfg))
                    for i in range(400, 700):
                        if rules.signal_at(g, fr, i).direction != 0:
                            found = (g, i)
                            break
                    if found:
                        break
                g, i = found
                agent.brain.b1.save_genome(g.id, 4, g.to_dict(), 0.3, 0.9, {}, status="candidate")
                self.assertTrue(agent._may_explore())
                res = agent._explore(cfg.symbol, candles[: i + 1], i, 10_000.0, 0, None, None)
                self.assertTrue(res.action.startswith("open:"), res.reason)
                pos = agent.brain.b1.load_positions()[cfg.symbol]
                self.assertEqual(pos.genome_id, g.id)                       # exits follow its own rules
                self.assertEqual(agent._genome_for_position(pos).id, g.id)
                self.assertTrue(agent.brain.b1.get_state(f"agent.open_reason:{cfg.symbol}").startswith("explore "))
                self.assertFalse(agent._may_explore())                     # the one slot is taken
            finally:
                agent.close()

    def test_off_by_default_and_refused_live(self):
        from crypto_agent.config import Config
        with self.assertRaises(ValueError):
            Config(mode="live", paper_explore=True).validate()
        with tempfile.TemporaryDirectory() as tmp:
            agent = TradingAgent(make_config(tmp))
            try:
                self.assertFalse(agent._may_explore())
            finally:
                agent.close()
