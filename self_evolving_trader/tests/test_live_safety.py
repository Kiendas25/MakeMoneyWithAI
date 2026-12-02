"""Safety tests for CcxtBroker: order-quantity rounding, the live-mode gates,
and reconciliation against the real exchange state.

ccxt is an optional dependency and is not installed in this environment, so
these tests never import it for real. Instead a fake ``ccxt`` module carrying
a small stub exchange is injected into ``sys.modules`` before construction,
matching the shape ``CcxtBroker`` actually calls: ``markets``,
``load_markets``, ``amount_to_precision``, ``create_order`` and
``fetch_balance``.
"""

import os
import sys
import tempfile
import types
import unittest

from crypto_agent.brain.hippocampus import Hippocampus
from crypto_agent.config import Config
from crypto_agent.execution.broker import (
    BrokerOrderError,
    CcxtBroker,
    LIVE_CONFIRMATION_ENV,
    LIVE_CONFIRMATION_VALUE,
    PaperBroker,
    ReconcileReport,
)


class FakeExchange:
    """Just enough of ccxt's unified exchange interface for CcxtBroker."""

    def __init__(self, config=None):
        self.config = config or {}
        self.password = None
        self.markets = {
            "BTC/USDT": {
                # step size of 0.001 BTC, minimum order value of 10 USDT
                "limits": {"amount": {"min": 0.001}, "cost": {"min": 10.0}},
                "precision": {"amount": 3},
            }
        }
        self.balance = {"free": {"USDT": 1_000.0, "BTC": 0.5}, "used": {}, "total": {}}
        self.load_markets_calls = 0
        self.orders = []  # (symbol, type, side, amount) for every create_order call
        self.next_order = None  # override the canned "closed, fully filled" response
        self.next_order_error = None
        self.open_orders = []

    def load_markets(self):
        self.load_markets_calls += 1
        return self.markets

    def amount_to_precision(self, symbol, amount):
        decimals = self.markets[symbol]["precision"]["amount"]
        return f"{amount:.{decimals}f}"

    def create_order(self, symbol, type_, side, amount, price=None, params=None):
        self.orders.append((symbol, type_, side, amount))
        if self.next_order_error is not None:
            raise self.next_order_error
        if self.next_order is not None:
            return self.next_order
        return {
            "id": "order-1",
            "status": "closed",
            "filled": amount,
            "average": 100.0,
            "fee": {"cost": amount * 100.0 * 0.001},
        }

    def fetch_balance(self):
        return self.balance

    def fetch_open_orders(self, symbol=None):
        return self.open_orders


class CcxtBrokerTestCase(unittest.TestCase):
    """Base class that arms the live-mode gates and injects a fake ccxt."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.brain = Hippocampus(f"{self.tmp.name}/brain1.sqlite3")
        self.addCleanup(self.brain.close)

        self._env_patches = {
            LIVE_CONFIRMATION_ENV: LIVE_CONFIRMATION_VALUE,
            "CRYPTO_AGENT_API_KEY": "key",
            "CRYPTO_AGENT_API_SECRET": "secret",
        }
        self._saved_env = {k: os.environ.get(k) for k in self._env_patches}
        os.environ.update(self._env_patches)
        self.addCleanup(self._restore_env)

        self._old_ccxt = sys.modules.get("ccxt")
        self.exchange = FakeExchange()
        fake_ccxt = types.ModuleType("ccxt")
        fake_ccxt.binance = lambda config=None, _exchange=self.exchange: _exchange
        sys.modules["ccxt"] = fake_ccxt
        self.addCleanup(self._restore_ccxt)

        self.cfg = Config(data_dir=self.tmp.name, mode="live", symbol="BTC/USDT",
                          exchange="binance", min_notional=10.0)

    def _restore_env(self):
        for key, old in self._saved_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    def _restore_ccxt(self):
        if self._old_ccxt is None:
            sys.modules.pop("ccxt", None)
        else:
            sys.modules["ccxt"] = self._old_ccxt

    def make_broker(self) -> CcxtBroker:
        return CcxtBroker(self.cfg, self.brain)


class TestLiveModeGates(CcxtBrokerTestCase):
    def test_refuses_without_live_mode(self):
        cfg = Config(data_dir=self.tmp.name, mode="paper", symbol="BTC/USDT", exchange="binance")
        with self.assertRaises(RuntimeError):
            CcxtBroker(cfg, self.brain)

    def test_refuses_without_confirmation_env(self):
        os.environ.pop(LIVE_CONFIRMATION_ENV, None)
        with self.assertRaises(RuntimeError):
            self.make_broker()

    def test_refuses_with_wrong_confirmation_value(self):
        os.environ[LIVE_CONFIRMATION_ENV] = "yes please"
        with self.assertRaises(RuntimeError):
            self.make_broker()

    def test_refuses_without_api_credentials(self):
        os.environ.pop("CRYPTO_AGENT_API_KEY", None)
        with self.assertRaises(RuntimeError):
            self.make_broker()

    def test_constructs_when_everything_is_armed(self):
        broker = self.make_broker()
        self.assertEqual(broker.name, "ccxt")
        # the live-armed event is what an operator would grep the log for
        events = self.brain.recent_events(50)
        self.assertTrue(any(e["kind"] == "broker" for e in events))


class TestQuantityRounding(CcxtBrokerTestCase):
    def test_loads_markets_on_construction(self):
        self.make_broker()
        self.assertEqual(self.exchange.load_markets_calls, 1)

    def test_quantity_rounds_down_to_step_size(self):
        broker = self.make_broker()
        # 0.046713 BTC at a 0.001 step must floor to 0.046, never round to 0.047
        rounded = broker._round_amount_down("BTC/USDT", 0.046713)
        self.assertAlmostEqual(rounded, 0.046, places=9)

    def test_exact_multiple_of_step_is_not_knocked_down(self):
        broker = self.make_broker()
        rounded = broker._round_amount_down("BTC/USDT", 0.045)
        self.assertAlmostEqual(rounded, 0.045, places=9)

    def test_market_order_sends_the_rounded_quantity_to_the_exchange(self):
        broker = self.make_broker()
        broker.market_order("buy", 0.146713, 100.0, 0)
        self.assertEqual(len(self.exchange.orders), 1)
        _, _, _, sent_amount = self.exchange.orders[0]
        self.assertAlmostEqual(sent_amount, 0.146, places=9)

    def test_sub_minimum_notional_is_refused(self):
        broker = self.make_broker()
        # 0.001 BTC (one step) at $100 is $0.10, far under the $10 minimum
        with self.assertRaises(BrokerOrderError):
            broker.market_order("buy", 0.0015, 100.0, 0)
        # and refusing it must not have sent anything to the exchange
        self.assertEqual(self.exchange.orders, [])

    def test_quantity_that_floors_to_zero_is_refused_before_reaching_the_exchange(self):
        broker = self.make_broker()
        with self.assertRaises(BrokerOrderError):
            broker.market_order("buy", 0.0004, 100.0, 0)  # under one 0.001 step
        self.assertEqual(self.exchange.orders, [])


class TestOrderFailureHandling(CcxtBrokerTestCase):
    def test_exchange_rejection_raises_and_does_not_report_a_fill(self):
        broker = self.make_broker()
        self.exchange.next_order_error = RuntimeError("insufficient balance")
        with self.assertRaises(BrokerOrderError):
            broker.market_order("buy", 0.01, 100.0, 0)
        # local cache must be untouched by an order that never filled
        self.assertAlmostEqual(broker.cash, 1_000.0)

    def test_zero_fill_status_raises_instead_of_a_phantom_fill(self):
        broker = self.make_broker()
        self.exchange.next_order = {"id": "x", "status": "open", "filled": 0.0}
        with self.assertRaises(BrokerOrderError):
            broker.market_order("buy", 0.01, 100.0, 0)
        self.assertAlmostEqual(broker.cash, 1_000.0)

    def test_full_fill_updates_the_local_cache(self):
        broker = self.make_broker()
        cash_before = broker.cash
        fill = broker.market_order("buy", 0.2, 100.0, 0)
        self.assertGreater(fill.qty, 0)
        self.assertLess(broker.cash, cash_before)


class TestEquityAcceptsThePriceMapAgentActuallyPasses(CcxtBrokerTestCase):
    """``TradingAgent.cycle()`` and ``status()`` always call ``equity()`` with a
    symbol->price dict once any candles have been fetched - never a bare
    float. Before the fix, ``CcxtBroker.equity`` only had the scalar branch
    ``PaperBroker.equity`` already handled, so this call shape raised
    ``TypeError`` on literally the first live cycle.
    """

    def test_equity_with_a_price_mapping_marks_every_holding(self):
        broker = self.make_broker()
        broker._cash = 700.0
        broker._holdings = {"BTC/USDT": 0.5}
        # exactly the call shape TradingAgent.cycle()/status() use: a
        # symbol->price dict, not a scalar.
        equity = broker.equity({"BTC/USDT": 100.0})
        self.assertAlmostEqual(equity, 700.0 + 0.5 * 100.0)

    def test_equity_mapping_marks_every_symbol_in_a_multi_symbol_book(self):
        broker = self.make_broker()
        broker._cash = 500.0
        broker._holdings = {"BTC/USDT": 0.1, "ETH/USDT": 2.0}
        equity = broker.equity({"BTC/USDT": 100.0, "ETH/USDT": 50.0})
        self.assertAlmostEqual(equity, 500.0 + 0.1 * 100.0 + 2.0 * 50.0)

    def test_equity_still_accepts_a_bare_scalar_for_the_primary_symbol(self):
        broker = self.make_broker()
        broker._cash = 700.0
        broker._holdings = {"BTC/USDT": 0.5}
        self.assertAlmostEqual(broker.equity(100.0), 700.0 + 0.5 * 100.0)


class TestPartialFillReportsTruth(CcxtBrokerTestCase):
    """``Fill.qty`` must always be what the exchange actually filled, never
    the requested (or step-rounded) amount - the caller sizes the resulting
    position from ``fill.qty`` and has no other way to learn that an order
    only partially filled.
    """

    def test_a_partial_exchange_fill_is_reported_as_partial_not_full(self):
        broker = self.make_broker()
        # the exchange only fills half of whatever quantity it is sent.
        self.exchange.next_order = {
            "id": "partial-1", "status": "closed", "filled": 0.1,
            "average": 100.0, "fee": {"cost": 0.1 * 100.0 * 0.001},
        }
        fill = broker.market_order("buy", 0.2, 100.0, 0)
        # the requested 0.2 (and its step-rounded form, also 0.2 here) must
        # never leak into the reported fill - only the true 0.1 that filled.
        self.assertAlmostEqual(fill.qty, 0.1, places=9)
        self.assertNotAlmostEqual(fill.qty, 0.2, places=9)
        # and the local book must reflect that same true amount, not the ask.
        self.assertAlmostEqual(broker.qty, 0.5 + 0.1, places=9)


class TestReconcile(CcxtBrokerTestCase):
    def test_reconcile_corrects_a_drifted_local_book_and_logs_it(self):
        broker = self.make_broker()
        # simulate a crash-mid-order: local cache still shows the pre-order
        # balance, but the exchange has already moved.
        broker._cash = 999.0
        broker._holdings = {"BTC/USDT": 0.4}
        self.exchange.balance = {"free": {"USDT": 700.0, "BTC": 0.55}, "used": {}, "total": {}}

        report = broker.reconcile()

        self.assertIsInstance(report, ReconcileReport)
        self.assertEqual(report.broker, "ccxt")
        self.assertFalse(report.clean)
        self.assertIn("cash", report.corrected)
        self.assertIn("holdings:BTC/USDT", report.corrected)
        self.assertAlmostEqual(broker.cash, 700.0)
        self.assertAlmostEqual(broker.qty, 0.55)

        events = self.brain.recent_events(50)
        self.assertTrue(any(e["kind"] == "reconcile" and e["level"] == "WARNING" for e in events))

    def test_reconcile_on_an_already_correct_book_reports_clean(self):
        broker = self.make_broker()
        report = broker.reconcile()
        self.assertTrue(report.clean)
        self.assertEqual(report.corrected, {})

    def test_reconcile_counts_open_orders(self):
        broker = self.make_broker()
        self.exchange.open_orders = [{"id": "a"}, {"id": "b"}]
        report = broker.reconcile()
        self.assertEqual(report.open_orders, 2)


class TestMultiSymbolReconcileKeepsEveryHolding(CcxtBrokerTestCase):
    """A ``--top5``-style universe holds positions in more than one symbol.

    ``reconcile()`` replaces ``_holdings`` wholesale with whatever
    ``_fetch_live_book()`` returns, so if that method only ever looked at the
    primary symbol's base asset, reconciling would silently delete every
    other position from the local book on the very first call.
    """

    def setUp(self):
        super().setUp()
        self.cfg = Config(
            data_dir=self.tmp.name, mode="live", symbol="BTC/USDT",
            symbols="ETH/USDT,SOL/USDT", exchange="binance", min_notional=10.0,
        )
        self.exchange.balance = {
            "free": {"USDT": 1_000.0, "BTC": 0.5, "ETH": 3.0, "SOL": 40.0},
            "used": {}, "total": {},
        }

    def test_fetch_live_book_reads_every_symbol_in_the_universe(self):
        broker = self.make_broker()
        # construction itself calls _fetch_live_book(); it must already have
        # picked up every symbol, not just the primary BTC/USDT.
        self.assertEqual(
            broker.holdings,
            {"BTC/USDT": 0.5, "ETH/USDT": 3.0, "SOL/USDT": 40.0},
        )

    def test_reconcile_does_not_delete_non_primary_holdings(self):
        broker = self.make_broker()
        report = broker.reconcile()
        self.assertTrue(report.clean)
        self.assertEqual(
            broker.holdings,
            {"BTC/USDT": 0.5, "ETH/USDT": 3.0, "SOL/USDT": 40.0},
        )

    def test_reconcile_still_notices_a_non_primary_symbol_drifting(self):
        broker = self.make_broker()
        # simulate a fill on ETH/USDT the local cache never learned about.
        self.exchange.balance = {
            "free": {"USDT": 1_000.0, "BTC": 0.5, "ETH": 5.0, "SOL": 40.0},
            "used": {}, "total": {},
        }
        report = broker.reconcile()
        self.assertIn("holdings:ETH/USDT", report.corrected)
        self.assertAlmostEqual(broker.holdings["ETH/USDT"], 5.0)
        self.assertAlmostEqual(broker.holdings["SOL/USDT"], 40.0)


class TestPaperBrokerReconcile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.brain = Hippocampus(f"{self.tmp.name}/brain1.sqlite3")
        self.addCleanup(self.brain.close)
        self.cfg = Config(data_dir=self.tmp.name, symbol="BTC/USDT", start_cash=5_000.0)
        self.broker = PaperBroker(self.cfg, self.brain)

    def test_reconcile_returns_the_same_report_shape_and_touches_nothing(self):
        self.broker.market_order("buy", 0.2, 100.0, 0)
        cash_before, holdings_before = self.broker.cash, self.broker.holdings

        report = self.broker.reconcile()

        self.assertIsInstance(report, ReconcileReport)
        self.assertEqual(report.broker, "paper")
        self.assertTrue(report.clean)
        self.assertEqual(report.corrected, {})
        self.assertEqual(report.open_orders, 0)
        self.assertEqual(self.broker.cash, cash_before)
        self.assertEqual(self.broker.holdings, holdings_before)


if __name__ == "__main__":
    unittest.main()


class TestCapitalCapAndTestnet(CcxtBrokerTestCase):
    """The agent's slice of a live account, and the testnet switch."""

    def capped(self, cap=100.0, **kw):
        self.cfg = Config(data_dir=self.tmp.name, mode="live", symbol="BTC/USDT",
                          exchange="binance", min_notional=10.0, live_capital_cap=cap, **kw)
        return CcxtBroker(self.cfg, self.brain)

    def test_cap_limits_cash_and_ignores_preexisting_coins(self):
        broker = self.capped(100.0)
        # account holds 1000 USDT and 0.5 BTC the agent never bought
        self.assertEqual(broker.cash, 100.0)
        self.assertEqual(broker.holdings, {})
        self.assertAlmostEqual(broker.equity({"BTC/USDT": 100.0}), 100.0)

    def test_ledger_follows_the_agents_own_fills_and_survives_restart(self):
        broker = self.capped(100.0)
        broker.market_order("buy", 0.5, 100.0, 0, "BTC/USDT")  # 50 USDT + fee
        self.assertAlmostEqual(broker.holdings["BTC/USDT"], 0.5)
        self.assertAlmostEqual(broker.cash, 100.0 - 50.0 - 0.05)
        reopened = CcxtBroker(self.cfg, self.brain)
        self.assertAlmostEqual(reopened.cash, broker.cash)
        self.assertAlmostEqual(reopened.holdings["BTC/USDT"], 0.5)

    def test_reconcile_can_shrink_the_ledger_never_grow_it(self):
        broker = self.capped(100.0)
        broker.market_order("buy", 0.5, 100.0, 0, "BTC/USDT")
        self.exchange.balance = {"free": {"USDT": 20.0, "BTC": 0.2}}
        broker.reconcile()
        self.assertAlmostEqual(broker.holdings["BTC/USDT"], 0.2)
        self.assertLessEqual(broker.cash, 20.0)

    def test_no_cap_keeps_the_old_whole_account_view(self):
        broker = self.capped(0.0)
        self.assertEqual(broker.cash, 1_000.0)

    def test_sandbox_switch_is_applied(self):
        calls = []
        self.exchange.set_sandbox_mode = lambda on: calls.append(on)
        self.capped(100.0, exchange_sandbox=True)
        self.assertEqual(calls, [True])

    def test_sandbox_on_an_exchange_without_testnet_refuses(self):
        with self.assertRaises(RuntimeError):
            self.capped(100.0, exchange_sandbox=True)

    def test_live_requires_the_intrabar_guard(self):
        with self.assertRaises(ValueError):
            Config.load(None, mode="live", intrabar_guard=False)


class TestKillFile(unittest.TestCase):
    def test_kill_file_flattens_and_stops(self):
        from pathlib import Path
        from crypto_agent.agent import TradingAgent
        from crypto_agent.core.types import Position
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=tmp, evolve_every_steps=0, consolidate_every_steps=0,
                         population_size=6, elite_count=2, poll_seconds=0.0)
            agent = TradingAgent(cfg)
            try:
                agent.broker.market_order("buy", 0.01, 100.0, 0, cfg.symbol)
                agent.brain.b1.save_position(cfg.symbol, Position(
                    symbol=cfg.symbol, qty=0.01, entry_price=100.0, entry_ts=0, stop=90.0,
                    take_profit=120.0, genome_id=agent.champion.id, regime="range_mid_vol"))
                (Path(tmp) / "KILL").write_text("stop")
                cycles = agent.run(max_steps=5)
                self.assertEqual(cycles, [])
                self.assertEqual(agent.brain.b1.load_positions(), {})
                self.assertTrue(agent.risk.halted)
            finally:
                agent.close()
