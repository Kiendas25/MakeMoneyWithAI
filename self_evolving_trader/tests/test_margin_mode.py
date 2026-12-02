"""Paper margin mode: isolated margin, leverage, liquidation, perpetual funding."""
import tempfile
import unittest

from crypto_agent.agent import FUNDING_KEY, TradingAgent
from crypto_agent.config import Config
from crypto_agent.core.types import Candle, Position, Signal
from crypto_agent.execution.risk import RiskManager
from crypto_agent.strategy import rules
from tests.test_invariants import make_config
from tests.test_overnight_fixes import gbm


def margin_cfg(tmp, **kw):
    base = dict(start_cash=100.0, min_notional=5.0, leverage=5.0, margin_per_trade=20.0,
                max_position_pct=0.2, max_open_positions=5, max_correlated_exposure_pct=1.0)
    base.update(kw)
    return make_config(tmp, **base)


class TestConfig(unittest.TestCase):
    def test_live_refuses_leverage_and_funding(self):
        with self.assertRaises(ValueError):
            Config(mode="live", leverage=5.0).validate()
        with self.assertRaises(ValueError):
            Config(mode="live", funding_enabled=True).validate()
        with self.assertRaises(ValueError):
            Config(leverage=200.0).validate()
        Config(leverage=5.0, margin_per_trade=20.0).validate()


class TestMarginSizing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = TradingAgent(margin_cfg(self.tmp.name))
        self.risk: RiskManager = self.agent.risk
        self.sig = Signal(1, 0.9, "long", {}, "x")

    def tearDown(self):
        self.agent.close()
        self.tmp.cleanup()

    def check(self, **kw):
        args = dict(equity=100.0, cash=100.0, price=100.0, stop=97.0, signal=self.sig,
                    risk_scale=1.0, now_ms=0, symbol="BTC/USDT")
        args.update(kw)
        return self.risk.check_entry(**args)

    def test_twenty_dollars_of_margin_controls_a_hundred(self):
        d = self.check()
        self.assertTrue(d.approved, d.reason)
        self.assertAlmostEqual(d.qty * 100.0, 100.0, places=6)      # $20 margin x 5

    def test_free_margin_limits_the_last_trade(self):
        d = self.check(used_margin=90.0)
        self.assertTrue(d.approved)
        self.assertAlmostEqual(d.qty * 100.0, 10.0 * 0.999 * 5, places=4)
        self.assertFalse(self.check(used_margin=99.5).approved)     # $0.5 x5 < $5 minimum

    def test_stop_beyond_liquidation_is_refused(self):
        d = self.check(stop=75.0)                                    # 25% away; liq at 19.6%
        self.assertFalse(d.approved)
        self.assertIn("liquidation", d.reason)

    def test_memory_can_shrink_but_never_grow_margin(self):
        self.assertAlmostEqual(self.check(size_mult=0.5).qty * 100, 50.0, places=6)
        self.assertAlmostEqual(self.check(size_mult=1.5).qty * 100, 100.0, places=6)


class TestLiquidationAndFunding(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = TradingAgent(margin_cfg(self.tmp.name, funding_enabled=True, allow_short=True))
        a = self.agent
        self.candles = gbm(600, 0.01, seed=3)
        self.genome = a.champion
        self.frame = rules.compute_frame(self.genome, self.candles)
        i = len(self.candles) - 1
        price = self.candles[i].close
        sig = Signal(-1, -0.9, "short test", {"score": -0.9}, "x")
        res = a._consider_entry(a.cfg.symbol, self.genome, self.frame, i, sig, 100.0)
        self.assertEqual(res.action, "open:short", res.reason)
        self.pos = a.brain.b1.load_positions()[a.cfg.symbol]
        self.price = price

    def tearDown(self):
        self.agent.close()
        self.tmp.cleanup()

    def test_position_carries_margin_and_liquidation_price(self):
        p = self.pos
        self.assertAlmostEqual(p.margin, 20.0, delta=0.05)
        self.assertEqual(p.leverage, 5.0)
        self.assertAlmostEqual(p.liq_price, p.entry_price * (1 + 0.2 - 0.004), places=6)

    def test_liquidation_closes_for_about_the_margin(self):
        a, p = self.agent, self.pos
        last = self.candles[-1]
        spike = Candle(last.ts + 3_600_000, last.close, p.liq_price * 1.01, last.close, last.close, 1)
        frame = rules.compute_frame(self.genome, self.candles + [spike])
        res = a._manage_position(a.cfg.symbol, p, self.genome, frame, len(self.candles),
                                 Signal(0, 0.0, "", {}, "x"), 100.0)
        self.assertEqual(res.action, "close:liquidation")
        self.assertLess(res.trade.pnl, -0.9 * p.margin)
        self.assertGreater(res.trade.pnl, -1.1 * p.margin)
        self.assertEqual(a.brain.b1.load_positions(), {})

    def test_short_receives_positive_funding_and_it_reaches_the_trade(self):
        a, p = self.agent, self.pos
        period = 8 * 3_600_000
        boundary = (p.entry_ts // period + 1) * period
        a.brain.b1.set_state(FUNDING_KEY, boundary - period)
        cash0 = a.broker.cash
        a._apply_funding(boundary + 1, {a.cfg.symbol: self.price})
        received = abs(p.qty) * self.price * a.cfg.funding_rate_8h
        self.assertAlmostEqual(a.broker.cash - cash0, received, places=9)
        p2 = a.brain.b1.load_positions()[a.cfg.symbol]
        self.assertAlmostEqual(p2.funding, -received, places=9)
        a._apply_funding(boundary + 2, {a.cfg.symbol: self.price})   # same boundary: nothing more
        self.assertAlmostEqual(a.broker.cash - cash0, received, places=9)
        res = a._close_position(a.cfg.symbol, p2, self.genome, "test", self.price, boundary + 3,
                                Signal(0, 0.0, "", {}, "x"))
        no_funding = (res.trade.exit_price - p2.entry_price) * p2.qty - res.trade.fees
        self.assertAlmostEqual(res.trade.pnl, no_funding + received, places=9)


if __name__ == "__main__":
    unittest.main()


class TestMaxLeverageMode(unittest.TestCase):
    def test_leverage_follows_the_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = TradingAgent(margin_cfg(tmp, leverage=125.0, leverage_mode="max"))
            try:
                sig = Signal(1, 0.9, "long", {}, "x")
                chk = lambda stop: agent.risk.check_entry(
                    equity=100.0, cash=100.0, price=100.0, stop=stop, signal=sig, risk_scale=1.0,
                    now_ms=0, symbol="BTC/USDT")
                wide, tight = chk(97.0), chk(99.5)
                # 3% stop: floor(1 / (0.03 + 0.004 + 0.002)) = 27x; 0.5% stop: 90x
                self.assertEqual((wide.leverage, tight.leverage), (27.0, 90.0))
                self.assertAlmostEqual(wide.qty * 100, 20 * 27, places=6)
                self.assertAlmostEqual(tight.qty * 100, 20 * 90, places=6)
                liq_dist = 1 / 27 - 0.004
                self.assertGreater(liq_dist, 0.03)            # liquidation beyond the stop
                self.assertFalse(chk(None).approved)
            finally:
                agent.close()
