"""Agent 10: pump.fun paper sniper (curve math, rules, replay, engine, learner)."""
import random
import tempfile
import unittest
from pathlib import Path

from crypto_agent.memecoin import curve
from crypto_agent.memecoin.engine import SniperConfig, SniperEngine
from crypto_agent.memecoin.strategy import (INITIAL_VSOL, Params, TokenTrace, Trade, learn,
                                            parse_event, simulate)

VTOK0 = 1_073_000_000.0
SOL_USD = 100.0


class Coin:
    """Drives a fake coin's curve and emits PumpPortal-style messages."""

    def __init__(self, mint="M1", creator="DEV", t0=1_000_000):
        self.mint, self.creator, self.t = mint, creator, t0
        self.vsol, self.vtok = INITIAL_VSOL, VTOK0

    def msg(self, side, trader, sol):
        k = self.vsol * self.vtok
        if side in ("buy", "create"):
            self.vsol += sol
        else:
            self.vsol -= sol
        self.vtok = k / self.vsol
        return {"txType": side, "mint": self.mint, "traderPublicKey": trader, "solAmount": sol,
                "vSolInBondingCurve": self.vsol, "vTokensInBondingCurve": self.vtok, "symbol": "TEST"}

    def trace(self, events):
        """events: list of (dt_ms, side, trader, sol) -> TokenTrace."""
        tr = None
        for dt, side, trader, sol in events:
            self.t += dt
            m = self.msg(side, trader, sol)
            t = parse_event(m, self.t)
            if tr is None:
                tr = TokenTrace(self.mint, "TEST", self.creator, self.t, [t])
            else:
                tr.add(t)
        return tr


def pump(n_buyers=10, sol=0.5, dt=1000, then=()):
    ev = [(0, "create", "DEV", 0.0)] + [(dt, "buy", f"w{i}", sol) for i in range(n_buyers)]
    return ev + list(then)


class TestCurve(unittest.TestCase):
    def test_round_trip_costs_fees_and_impact(self):
        tok = curve.buy_tokens(30.0, VTOK0, 0.2)
        back = curve.sell_sol(30.0 + 0.2 * (1 - curve.FEE), VTOK0 - tok, tok)
        self.assertLess(back, 0.2)
        self.assertGreater(back, 0.2 * (1 - 2 * curve.FEE) * 0.999)
        self.assertEqual(curve.buy_tokens(30, VTOK0, 0), 0.0)
        self.assertEqual(curve.sell_sol(0, VTOK0, 5), 0.0)

    def test_parse_event_rejects_garbage(self):
        self.assertIsNone(parse_event({"txType": "buy"}, 0))
        self.assertIsNone(parse_event({"txType": "x", "vSolInBondingCurve": 1, "vTokensInBondingCurve": 1}, 0))
        self.assertIsNone(parse_event({"txType": "buy", "vSolInBondingCurve": "a",
                                       "vTokensInBondingCurve": 1}, 0))
        t = parse_event({"txType": "buy", "vSolInBondingCurve": 31.5, "vTokensInBondingCurve": 1e9}, 5)
        self.assertAlmostEqual(t.sol, 1.5)          # inferred from the reserve change


class TestReplay(unittest.TestCase):
    P = Params(min_age_s=3, min_buyers=8, min_net_sol=2.0, min_momentum=0.05)

    def test_quick_profit_within_seconds(self):
        ev = pump(then=[(500, "buy", f"x{i}", 1.5) for i in range(12)])
        r = simulate(Coin().trace(ev), self.P, size_sol=0.2, prio_sol=0.0003, latency_ms=1500)
        self.assertEqual(r["reason"], "quick_profit")
        self.assertGreater(r["pnl"], self.P.take_profit * 0.8)
        self.assertLess(r["held_s"], 30)

    def test_dev_dump_exits(self):
        ev = pump(then=[(500, "buy", "x", 0.3), (1000, "sell", "DEV", 3.0), (5000, "buy", "y", 0.1)])
        r = simulate(Coin().trace(ev), self.P, 0.2, 0.0003, 1500)
        self.assertEqual(r["reason"], "dev_sold")
        self.assertLess(r["pnl"], 0)

    def test_no_demand_no_trade(self):
        ev = pump(n_buyers=3)
        self.assertIsNone(simulate(Coin().trace(ev), self.P, 0.2, 0.0003, 1500))

    def test_idle_exit_fills_at_the_quiet_price(self):
        ev = pump(then=[(500, "buy", "x", 0.2), (120_000, "buy", "late", 20.0)])
        r = simulate(Coin().trace(ev), self.P, 0.2, 0.0003, 1500)
        self.assertEqual(r["reason"], "idle")
        self.assertLess(r["pnl"], 0.1)               # never sees the late 20 SOL pump


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.eng = SniperEngine(self.dir, SniperConfig(latency_ms=1500), sol_usd=SOL_USD)
        self.eng.params = Params(min_age_s=3, min_buyers=8, min_net_sol=2.0, min_momentum=0.05)

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def feed(self, coin, events):
        subs = []
        for dt, side, trader, sol in events:
            coin.t += dt
            subs += self.eng.on_event(coin.msg(side, trader, sol), coin.t)
            self.eng.tick(coin.t)
        return subs

    def test_buys_after_latency_and_takes_quick_profit(self):
        c = Coin()
        subs = self.feed(c, pump())
        self.assertEqual(subs, ["M1"])
        self.assertTrue("M1" in self.eng.pending or "M1" in self.eng.held)
        self.feed(c, [(2000, "buy", "z", 0.1)])
        self.assertIn("M1", self.eng.held)
        self.assertAlmostEqual(self.eng.cash, 80.0)
        self.feed(c, [(500, "buy", f"x{i}", 1.5) for i in range(12)] + [(2000, "buy", "q", 0.01)])
        trades = self.eng.b1.recent_trades(5)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].reason_close, "quick_profit")
        self.assertGreater(trades[0].pnl, 4.0)             # +$4 or more on $20
        self.assertGreater(self.eng.cash, 100.0)
        self.assertEqual(self.eng.held, {})

    def test_cap_of_five_positions(self):
        for k in range(6):
            c = Coin(mint=f"M{k}", t0=1_000_000 + k)
            self.feed(c, pump())
            self.feed(c, [(2000, "buy", "z", 0.1)])
        self.assertEqual(len(self.eng.held), 5)
        mix = {r["action"] for r in self.eng.b1.recent_decisions(20)}
        self.assertIn("veto:risk", mix)

    def test_position_survives_restart(self):
        c = Coin()
        self.feed(c, pump() + [(2000, "buy", "z", 0.1)])
        self.assertIn("M1", self.eng.held)
        self.eng.close()
        self.eng = SniperEngine(self.dir, SniperConfig(latency_ms=1500), sol_usd=SOL_USD)
        self.assertIn("M1", self.eng.held)
        self.assertAlmostEqual(self.eng.cash, 80.0)
        # no trades after the restart: the idle exit still closes it
        self.eng.tick(c.t + 1000)
        self.eng.tick(c.t + 200_000)
        self.eng.tick(c.t + 205_000)
        self.assertEqual(self.eng.held, {})
        self.assertIn(self.eng.b1.recent_trades(1)[0].reason_close, ("idle", "time_stop"))

    def test_expired_coins_are_recorded_for_learning(self):
        c = Coin()
        self.feed(c, pump(n_buyers=4))
        dropped = self.eng.tick(c.t + 400_000)
        self.assertEqual(dropped, ["M1"])
        self.assertEqual(len(self.eng.load_traces(0)), 1)


class TestLearner(unittest.TestCase):
    def test_learns_on_recorded_coins(self):
        rng = random.Random(4)
        traces = []
        for k in range(300):
            c = Coin(mint=f"C{k}", t0=k * 600_000)
            good = rng.random() < 0.4
            tail = ([(400, "buy", f"x{i}", 1.2) for i in range(10)] if good else
                    [(800, "sell", f"w{i}", 0.6) for i in range(8)])
            traces.append(c.trace(pump(n_buyers=rng.randint(4, 14), sol=rng.uniform(0.2, 0.8),
                                       then=tail + [(3000, "buy", "end", 0.01)])))
        best, rep = learn(traces, Params(), 0.2, 0.0003, 1500, random.Random(1), candidates=12)
        self.assertEqual(rep["traces"], 300)
        self.assertIn("incumbent_hold", rep)
        self.assertIsInstance(best, Params)


if __name__ == "__main__":
    unittest.main()


class TestSolanaFeed(unittest.TestCase):
    def setUp(self):
        import base64, struct
        from crypto_agent.memecoin import solana_feed as sf
        self.sf, self.b64, self.struct = sf, base64.b64encode, struct
        self.mint, self.user = bytes(range(32)), bytes([7] * 32)

    def trade(self, buy=True, vsol=31.5):
        s = self.struct
        return (self.sf.TRADE_DISC + self.mint + s.pack("<QQ", 1_500_000_000, 2_000_000_000)
                + bytes([1 if buy else 0]) + self.user + s.pack("<qQQ", 1795925487, int(vsol * 1e9),
                                                                 int(1_000_000_000 * 1e6)) + b"\0" * 64)

    def create(self):
        s = self.struct
        def st(x):
            b = x.encode()
            return s.pack("<I", len(b)) + b
        return (self.sf.CREATE_DISC + st("Top G") + st("TPG") + st("https://ipfs/x")
                + self.mint + bytes([9] * 32) + self.user + b"\0" * 40)

    def note(self, payloads, err=None):
        return {"method": "logsNotification", "params": {"result": {"value": {
            "err": err, "logs": ["Program log: Instruction: Buy"]
            + ["Program data: " + self.b64(p).decode() for p in payloads]}}}}

    def test_decodes_create_then_trade_in_pumpportal_shape(self):
        msgs = self.sf.messages_from_notification(self.note([self.trade(), self.create()]))
        self.assertEqual([m["txType"] for m in msgs], ["create", "buy"])
        c, t = msgs
        self.assertEqual(c["symbol"], "TPG")
        self.assertEqual(c["mint"], t["mint"])
        self.assertEqual(c["traderPublicKey"], self.sf.b58encode(self.user))
        self.assertAlmostEqual(t["solAmount"], 1.5)
        self.assertAlmostEqual(t["vSolInBondingCurve"], 31.5)
        self.assertAlmostEqual(t["vTokensInBondingCurve"], 1e9)
        self.assertIsNotNone(parse_event(t, 0))

    def test_failed_transactions_and_garbage_are_skipped(self):
        self.assertEqual(self.sf.messages_from_notification(self.note([self.trade()], err={"x": 1})), [])
        self.assertEqual(self.sf.messages_from_notification(self.note([b"junk", self.trade(vsol=0)])), [])
        bad = {"method": "logsNotification", "params": {"result": {"value": {
            "err": None, "logs": ["Program data: !!!notbase64", 5, None]}}}}
        self.assertEqual(self.sf.messages_from_notification(bad), [])
        self.assertEqual(self.sf.messages_from_notification({}), [])
        self.assertIsNone(self.sf.decode_event(self.sf.TRADE_DISC + b"\0" * 10))

    def test_b58_known_value(self):
        self.assertEqual(self.sf.b58encode(b"\0\0\x01"), "112")


class TestPumpMemory(unittest.TestCase):
    HOT = {"momentum": 2.0, "net_sol": 45.0, "vsol": 52.0, "buyers": 20, "age_s": 5}
    SLOW = {"momentum": 0.3, "net_sol": 8.0, "vsol": 34.0, "buyers": 8, "age_s": 5}

    def test_vetoes_setups_that_kept_losing_and_trims_mild_ones(self):
        from crypto_agent.memecoin.memory import PumpMemory
        with tempfile.TemporaryDirectory() as tmp:
            m = PumpMemory(Path(tmp) / "b2.sqlite3")
            self.assertEqual(m.judge(self.SLOW)[:2], (True, 1.0))          # too little memory yet
            for i in range(8):
                m.add_trade("S", self.SLOW, -0.15, "dev_sold", 1000 + i, 4)
                m.add_trade("H", self.HOT, 0.4 if i % 2 else -0.3, "quick_profit", 2000 + i, 9)
            allow, mult, note = m.judge(self.SLOW)
            self.assertFalse(allow, note)
            allow, mult, _ = m.judge(self.HOT)
            self.assertTrue(allow)
            self.assertEqual(mult, 1.0)                                    # never sizes up
            m.close()
            again = PumpMemory(Path(tmp) / "b2.sqlite3")                    # persisted
            self.assertEqual(len(again), 16)
            lessons = again.reflect([{"features": self.SLOW, "pnl": -3.0, "pnl_pct": -0.15,
                                      "reason": "stop_loss"}] * 3)
            self.assertTrue(any("stop" in l for l in lessons))
            again.close()


class TestEngineMemory(unittest.TestCase):
    def test_backfill_veto_and_learning_in_a_worker_thread(self):
        import threading
        from crypto_agent.core.types import Trade as BookTrade
        from crypto_agent.memecoin.engine import SniperConfig, SniperEngine
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            eng = SniperEngine(d, SniperConfig(), sol_usd=SOL_USD)
            slow = {"momentum": 0.3, "net_sol": 8.0, "vsol": 34.0, "buyers": 8.0, "age_s": 5.0,
                    "dev_sold": 0.0, "trades": 9.0}
            import json as _j
            for i in range(10):     # past trades recorded before Brain 2 existed
                eng.b1.record_trade(BookTrade("OLD", "long", 1.0, i, 1.0, i + 1, 0.8, -4.0, -0.2, 0.5,
                                              _j.dumps(slow), "dev_sold", "p", "pump"))
            eng.memory.close()
            (d / "brain2_semantic.sqlite3").unlink()
            eng.close()
            eng = SniperEngine(d, SniperConfig(), sol_usd=SOL_USD)          # backfills on start
            try:
                self.assertEqual(len(eng.memory), 10)
                self.assertFalse(eng.memory.judge(slow)[0])
                # the learner must work from the runner's worker thread
                rng = random.Random(2)
                for k in range(220):
                    c = Coin(mint=f"Z{k}", t0=k * 400_000)
                    eng._archive(c.trace(pump(n_buyers=rng.randint(3, 12))))
                box = {}
                th = threading.Thread(target=lambda: box.update(r=eng.maybe_learn(220 * 400_000, force=True)))
                th.start(); th.join()
                self.assertIn("incumbent_hold", box["r"])
            finally:
                eng.close()


class TestReconnectBackoff(unittest.TestCase):
    def test_long_lived_connection_reconnects_at_once(self):
        from crypto_agent.memecoin.__main__ import next_backoff
        self.assertEqual(next_backoff(60.0, 120.0), 1.0)      # worked for 2 min, then dropped
        self.assertEqual(next_backoff(1.0, 0.5), 2.0)         # failing immediately: back off
        self.assertEqual(next_backoff(32.0, 1.0), 60.0)
