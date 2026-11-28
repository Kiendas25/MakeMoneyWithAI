"""Intrabar stop/target guard, realistic exit fills, and paper auto-reset."""
import tempfile
import unittest

from crypto_agent.agent import TradingAgent
from crypto_agent.config import Config
from crypto_agent.core.types import Position, timeframe_ms
from crypto_agent.data.providers import SyntheticProvider


class QuotedSynthetic(SyntheticProvider):
    """Synthetic candles plus a controllable live quote."""

    def __init__(self, seed=11):
        super().__init__(seed=seed)
        self.quote = None

    def latest_price(self, symbol):
        return self.quote


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(data_dir=self.tmp.name, provider="synthetic", mode="paper",
                          timeframe="1h", history_bars=900, oos_bars=200, population_size=6,
                          elite_count=2, evolve_every_steps=0, consolidate_every_steps=0,
                          poll_seconds=0.0, seed=11, start_cash=100.0, min_notional=1.0)
        self.provider = QuotedSynthetic(seed=self.cfg.seed)
        self.agent = TradingAgent(self.cfg, provider=self.provider)
        candles = self.provider.fetch_ohlcv(self.cfg.symbol, "1h", self.cfg.history_bars)
        self.step = timeframe_ms("1h")
        self.now = candles[0].ts + 400 * self.step
        self.agent.step(now_ms=self.now)  # consume this bar
        self.price = candles[399].close

    def tearDown(self):
        self.agent.close()
        self.tmp.cleanup()

    def open_long(self, stop, target, qty=0.0005):
        self.agent.broker.market_order("buy", qty, self.price, self.now, self.cfg.symbol)
        self.agent.brain.b1.save_position(self.cfg.symbol, Position(
            symbol=self.cfg.symbol, qty=qty, entry_price=self.price, entry_ts=self.now,
            stop=stop, take_profit=target, genome_id=self.agent.champion.id, regime="range_mid_vol"))


class TestIntrabarGuard(Base):
    def test_stop_crossed_between_bars_exits_at_the_live_price(self):
        self.open_long(stop=self.price * 0.98, target=self.price * 1.05)
        self.provider.quote = self.price * 0.95  # gapped well through the stop
        res = self.agent.step(now_ms=self.now + 60_000)  # same bar, 1 minute later
        self.assertEqual(res.action, "close:stop_loss")
        self.assertIsNone(self.agent.brain.b1.load_positions().get(self.cfg.symbol))
        # filled near the live quote (minus slippage), not at the kinder stop level
        self.assertLess(res.trade.exit_price, self.price * 0.951)

    def test_target_crossed_between_bars_takes_profit(self):
        self.open_long(stop=self.price * 0.98, target=self.price * 1.02)
        self.provider.quote = self.price * 1.03
        res = self.agent.step(now_ms=self.now + 60_000)
        self.assertEqual(res.action, "close:take_profit")
        self.assertGreater(res.trade.pnl, 0)

    def test_quiet_price_keeps_waiting(self):
        self.open_long(stop=self.price * 0.98, target=self.price * 1.05)
        self.provider.quote = self.price * 1.001
        res = self.agent.step(now_ms=self.now + 60_000)
        self.assertEqual(res.action, "waiting")
        self.assertIsNotNone(self.agent.brain.b1.load_positions().get(self.cfg.symbol))

    def test_no_live_quote_means_no_guess(self):
        self.open_long(stop=self.price * 0.98, target=self.price * 1.05)
        self.provider.quote = None
        res = self.agent.step(now_ms=self.now + 60_000)
        self.assertEqual(res.action, "waiting")


class TestPaperAutoReset(Base):
    def test_bust_resets_book_counts_it_and_trades_on(self):
        self.agent.cfg.paper_auto_reset = True
        self.open_long(stop=None, target=None, qty=0.001)
        self.agent.risk.halt("drawdown 25% >= 20%")
        res = self.agent.cycle(now_ms=self.now + 60_000)
        self.assertIn("paper_reset", [r.action for r in res.results])
        self.assertAlmostEqual(self.agent.broker.cash, 100.0)
        self.assertEqual(self.agent.broker.holdings, {})
        self.assertFalse(self.agent.risk.halted)
        self.assertEqual(self.agent.brain.b1.get_state("paper.resets"), 1)
        log = self.agent.brain.b1.get_state("paper.reset_log")
        self.assertEqual(len(log), 1)
        self.assertIn("drawdown", log[0]["reason"])

    def test_off_by_default_stays_halted(self):
        self.agent.risk.halt("drawdown 25% >= 20%")
        self.agent.cycle(now_ms=self.now + 60_000)
        self.assertTrue(self.agent.risk.halted)

    def test_refused_in_live_mode(self):
        with self.assertRaises(ValueError):
            Config.load(None, mode="live", paper_auto_reset=True)


if __name__ == "__main__":
    unittest.main()
