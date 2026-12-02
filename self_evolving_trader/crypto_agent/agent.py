"""The autonomous agent loop.

One iteration is:

    perceive -> recall -> decide -> risk-check -> act -> record -> (evolve)

Perception is closed candles only. Recall asks Brain 2 what situations like this
one produced. Decision comes from the champion genome. The risk manager holds a
veto. Everything that happens is written to Brain 1, and on a cadence the agent
consolidates its episodes into lessons and runs a generation of evolution
against its own recent history.

The loop is designed to be interruptible at any point: all state lives in the
two brains, so ``Ctrl-C`` and a restart resume mid-position without confusion.
"""

from __future__ import annotations

import collections
import dataclasses
import json
import logging
import os
import signal
import time
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional

from .brain.memory import DualBrain, MemoryBias
from .config import Config
from .core.types import Candle, Lesson, Position, Signal, Trade, timeframe_ms
from .data.providers import make_provider
from .evolution.engine import EvolutionEngine, GenerationReport
from .evolution.reflect import make_reflector
from .execution.broker import make_broker
from .execution.risk import RiskManager
from .strategy import rules
from .strategy.genome import Genome

log = logging.getLogger(__name__)

STEP_COUNT_KEY = "agent.steps"
LAST_BAR_KEY = "agent.last_bar_ts"
HEARTBEAT_KEY = "agent.heartbeat"
FUNDING_KEY = "funding.last_ts"


@dataclass
class StepResult:
    """What the agent decided about one symbol on one bar."""

    ts: int
    price: float
    equity: float
    action: str
    reason: str
    symbol: str = ""
    signal: Optional[Signal] = None
    trade: Optional[Trade] = None
    bias: Optional[MemoryBias] = None
    generation: Optional[GenerationReport] = None
    lessons: List[str] = field(default_factory=list)

    def line(self) -> str:
        market = f"{self.symbol:<9} " if self.symbol else ""
        head = (f"[{_fmt_ts(self.ts)}] {market}{self.action:<14} "
                f"px={self.price:,.2f} eq={self.equity:,.2f}")
        return f"{head}  {self.reason}"


@dataclass
class CycleResult:
    """One pass over the whole universe."""

    ts: int
    equity: float
    results: List[StepResult] = field(default_factory=list)
    generation: Optional[GenerationReport] = None
    lessons: List[str] = field(default_factory=list)

    @property
    def notable(self) -> List[StepResult]:
        return [r for r in self.results if r.action not in ("flat", "hold", "waiting", "no_data")]


class TradingAgent:
    def __init__(
        self,
        cfg: Config,
        brain: Optional[DualBrain] = None,
        provider=None,
        broker=None,
        record_config: bool = True,
    ) -> None:
        cfg.ensure_dirs()
        self.cfg = cfg
        self.brain = brain or DualBrain(cfg)
        self.provider = provider or make_provider(cfg, self.brain.b1)
        self.broker = broker or make_broker(cfg, self.brain.b1)
        self.risk = RiskManager(cfg, self.brain.b1)
        self.engine = EvolutionEngine(cfg, self.brain)
        self.reflector = make_reflector(cfg)
        from .strategy.metafilter import from_config as _metafilter
        self.metafilter = _metafilter(cfg)
        self.radar = None
        if cfg.radar_enabled:
            from .radar import Radar
            self.radar = Radar(cfg, self.brain.b1)
        self._stop = False
        self._champion: Optional[Genome] = None
        # Only a trading agent records what it booted with. An inspection
        # command constructing one must not overwrite the running agent's
        # config with its own defaults - that is how `status` ended up
        # reporting synthetic 1h while a 5m Binance agent was live.
        if record_config:
            self.brain.b1.set_state("agent.config", cfg.to_dict())

    # ------------------------------------------------------------------
    def close(self) -> None:
        self.brain.close()

    def __enter__(self) -> "TradingAgent":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    @property
    def champion(self) -> Genome:
        if self._champion is None:
            self._champion = self.engine.champion()
        return self._champion

    def refresh_champion(self) -> Genome:
        self._champion = self.engine.champion()
        return self._champion

    def _genome_for_position(self, position: Position) -> Genome:
        """Manage an open position with the genome that opened it.

        A promotion mid-trade must not silently change the stop and target of a
        position that was sized under different rules.
        """
        if position.genome_id and position.genome_id != self.champion.id:
            record = self.brain.b1.get_genome(position.genome_id)
            if record:
                return Genome.from_dict(record["genes"], record["generation"], "position_owner")
        return self.champion

    # ------------------------------------------------------------------
    def closed_candles(self, now_ms: Optional[int] = None,
                       symbol: Optional[str] = None) -> List[Candle]:
        """Only fully closed bars. Acting on a forming candle is how a backtest
        that looks profitable turns into a live system that buys wicks."""
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        step = timeframe_ms(self.cfg.timeframe)
        raw = self.provider.fetch_ohlcv(
            symbol or self.cfg.symbol, self.cfg.timeframe, self.cfg.history_bars
        )
        return [c for c in raw if c.ts + step <= now]

    def perceive(self, now_ms: int) -> Dict[str, List[Candle]]:
        """Fetch every symbol before deciding anything.

        Marking the book to market needs all the prices, and a risk check that
        saw only one of them would size the second entry against a stale
        equity figure.
        """
        history: Dict[str, List[Candle]] = {}
        for symbol in self.cfg.symbol_list:
            try:
                candles = self.closed_candles(now_ms, symbol)
            except Exception as exc:  # one bad market must not stop the rest
                log.warning("could not fetch %s: %s", symbol, exc)
                self.brain.b1.log_event("fetch_error", f"{symbol}: {exc}", level="WARNING")
                continue
            if candles:
                history[symbol] = candles
        return history

    # ------------------------------------------------------------------
    def step(self, now_ms: Optional[int] = None) -> StepResult:
        """One decision on the primary symbol - the single-market view."""
        cycle = self.cycle(now_ms)
        for result in cycle.results:
            if result.symbol == self.cfg.symbol:
                return result
        return StepResult(cycle.ts, 0.0, cycle.equity, "no_data",
                          "no closed candles for the primary symbol",
                          symbol=self.cfg.symbol)

    def cycle(self, now_ms: Optional[int] = None) -> CycleResult:
        """Walk the whole universe once: perceive, then decide per symbol."""
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        # Wall-clock proof of life for dashboards. Bar timestamps cannot serve:
        # a 1h agent's newest closed bar is always 1-2 hours old.
        self.brain.b1.set_state(HEARTBEAT_KEY, int(time.time() * 1000))
        history = self.perceive(now)
        prices = self._marks({sym: candles[-1].close for sym, candles in history.items()})
        self._apply_funding(now, prices)
        equity = self.broker.equity(prices) if prices else self.broker.cash

        if not history:
            return CycleResult(now, equity, [StepResult(
                now, 0.0, equity, "no_data", "no market data available", symbol=self.cfg.symbol)])

        newest_ts = max(candles[-1].ts for candles in history.values())
        if self.radar is not None:
            try:
                self.radar.refresh()
            except Exception as exc:  # the radar must never stop trading decisions
                log.warning("radar refresh failed: %s", exc)
        self.risk.observe_equity(equity, newest_ts)
        reset = self._maybe_paper_reset(prices, newest_ts)
        if reset is not None:
            return reset
        positions = self.brain.b1.load_positions()
        exposure = sum(abs(p.qty) * prices.get(sym, p.entry_price)
                       for sym, p in positions.items())
        self.brain.b1.record_equity(newest_ts, equity, self.broker.cash, exposure)

        if self.brain.b1.get_state(LAST_BAR_KEY) == newest_ts:
            guarded = self._intrabar_guard(now, prices) if self.cfg.intrabar_guard else []
            if guarded:
                return CycleResult(newest_ts, self.broker.equity(prices), guarded)
            return CycleResult(newest_ts, equity, [StepResult(
                newest_ts, prices.get(self.cfg.symbol, 0.0), equity, "waiting",
                "no new closed bar yet", symbol=self.cfg.symbol)])
        self.brain.b1.set_state(LAST_BAR_KEY, newest_ts)

        steps = int(self.brain.b1.get_state(STEP_COUNT_KEY, 0)) + 1
        self.brain.b1.set_state(STEP_COUNT_KEY, steps)

        results: List[StepResult] = []
        for symbol, candles in history.items():
            if len(candles) < 80:
                results.append(StepResult(
                    candles[-1].ts, candles[-1].close, equity, "no_data",
                    f"only {len(candles)} closed candles available", symbol=symbol))
                continue
            position = positions.get(symbol)
            genome = self._genome_for_position(position) if position else self.champion
            frame = rules.compute_frame(genome, candles, min_edge=rules.min_edge_for(self.cfg))
            i = len(candles) - 1
            signal = rules.signal_at(genome, frame, i)
            if position is not None:
                results.append(self._manage_position(
                    symbol, position, genome, frame, i, signal, equity, prices))
            else:
                open_count = len(self.brain.b1.load_positions())
                result = self._consider_entry(
                    symbol, genome, frame, i, signal, equity, open_count,
                    history=history, prices=prices)
                if result.action == "flat" and self._may_explore():
                    result = self._explore(symbol, candles, i, equity, open_count,
                                           history, prices) or result
                results.append(result)

        cycle = CycleResult(newest_ts, self.broker.equity(prices), results)
        cycle.lessons = self._maybe_maintenance(steps, history, cycle)
        return cycle

    # ------------------------------------------------------------------
    def _manage_position(
        self, symbol: str, position: Position, genome: Genome, frame: rules.Frame,
        i: int, signal: Signal, equity: float, prices: Optional[Dict[str, float]] = None
    ) -> StepResult:
        candle = frame.candles[i]
        position.bars_held += 1
        # Same ordering as the backtester, for the same reason: test the stop
        # that was already in force before this bar opened. Ratcheting with bar
        # i's close and then checking that new level against bar i's own
        # low/high is lookahead, and doing it here but not there would recreate
        # the live-versus-backtest divergence the shared rule engine exists to
        # prevent. The ratchet is applied below, taking effect from bar i + 1.
        if self._liquidated(position, candle.low, candle.high):
            return self._close_position(symbol, position, genome, "liquidation",
                                        float(position.liq_price), candle.ts, signal, prices)
        reason = rules.exit_reason(genome, frame, i, position, signal)

        if not reason:
            position.stop = rules.update_trailing_stop(genome, frame, i, position)
            self.brain.b1.save_position(symbol, position)
            self.brain.b1.record_decision(
                candle.ts, symbol, "hold", signal, genome.id, executed=False
            )
            return StepResult(
                candle.ts, candle.close, equity, "hold",
                f"holding {position.side} from {position.entry_price:,.2f} "
                f"({position.unrealized_pct(candle.close) * 100:+.2f}%), stop {position.stop or 0:,.2f}",
                symbol=symbol,
                signal=signal,
            )

        # The agent exits with a market order placed after the bar has closed,
        # so the price it can actually get is the close - not the stop or the
        # target level the bar happened to touch on the way. Filling paper
        # exits at the level made paper results look better than live ones
        # could be. The intrabar guard is what catches levels in time.
        return self._close_position(symbol, position, genome, reason, candle.close,
                                    candle.ts, signal, prices)

    def _close_position(
        self, symbol: str, position: Position, genome: Genome, reason: str,
        exit_price: float, ts: int, signal: Signal,
        prices: Optional[Dict[str, float]] = None,
    ) -> StepResult:
        side = "sell" if position.qty > 0 else "buy"
        fill = self.broker.market_order(side, abs(position.qty), exit_price, ts, symbol)
        closed_qty = abs(getattr(fill, "qty", abs(position.qty)) or 0.0) or abs(position.qty)
        closed_qty = min(closed_qty, abs(position.qty))
        signed_closed = closed_qty * (1 if position.qty > 0 else -1)
        entry_notional = abs(position.entry_price * signed_closed)
        entry_fee = entry_notional * (self.cfg.fee_bps / 10_000.0)
        share = closed_qty / abs(position.qty) if position.qty else 1.0
        funding = position.funding * share
        pnl = (fill.price - position.entry_price) * signed_closed - fill.fee - entry_fee - funding
        trade = Trade(
            symbol=symbol,
            side=position.side,
            qty=closed_qty,
            entry_ts=position.entry_ts,
            entry_price=position.entry_price,
            exit_ts=ts,
            exit_price=fill.price,
            pnl=pnl,
            pnl_pct=pnl / entry_notional if entry_notional else 0.0,
            fees=fill.fee + entry_fee,
            reason_open=self.brain.b1.get_state(f"agent.open_reason:{symbol}", "") or "",
            reason_close=reason,
            genome_id=position.genome_id or genome.id,
            regime=position.regime,
        )
        self.brain.remember_trade(trade)
        # A partial exit leaves real exposure behind. Clearing the whole position
        # would orphan it: still held on the exchange, invisible to every risk
        # check, with nothing left to trigger its stop. Keep managing what did
        # not sell.
        remainder = abs(position.qty) - closed_qty
        if remainder > abs(position.qty) * 1e-6:
            position.qty = remainder * (1 if position.qty > 0 else -1)
            position.funding -= funding
            position.margin *= (1.0 - share)
            self.brain.b1.save_position(symbol, position)
            self.brain.b1.log_event(
                "exit_partial",
                f"{symbol}: exited {closed_qty:.8f}, still holding {remainder:.8f}",
                {"closed": closed_qty, "remaining": remainder}, level="WARNING")
        else:
            self.brain.b1.save_position(symbol, None)
        marks = dict(prices or {})
        marks[symbol] = exit_price
        equity_after = self.broker.equity(marks)
        self.risk.on_trade_closed(trade, equity_after)
        self.brain.b1.record_decision(
            ts, symbol, f"close:{reason}", signal, genome.id, executed=True
        )
        return StepResult(
            ts, exit_price, equity_after, f"close:{reason}",
            f"closed {trade.side} at {fill.price:,.2f} for {trade.pnl_pct * 100:+.2f}% "
            f"({trade.pnl:+,.2f})",
            symbol=symbol,
            signal=signal,
            trade=trade,
        )

    # ------------------------------------------------------------------
    def _marks(self, prices: Dict[str, float]) -> Dict[str, float]:
        """Fresh prices, plus a mark for every holding that has none this cycle.

        A failed fetch (exchanges do answer HTTP 500) used to leave a held
        symbol out of the map, and the broker marks a missing symbol at 0: a
        long vanished from equity, the drawdown kill switch fired, and paper
        mode booked a bust that never happened. A holding with no fresh quote
        is marked at its last stored close, else its entry price.
        """
        marks = dict(prices)
        positions = None
        for symbol in self.broker.holdings:
            if symbol in marks:
                continue
            rows = self.brain.b1.load_candles(symbol, self.cfg.timeframe, 1)
            if rows:
                marks[symbol] = rows[-1].close
                continue
            if positions is None:
                positions = self.brain.b1.load_positions()
            if symbol in positions:
                marks[symbol] = positions[symbol].entry_price
        return marks

    def _maybe_paper_reset(self, prices: Dict[str, float], ts: int) -> Optional["CycleResult"]:
        """Paper-only bust-and-restart, so a $100 experiment keeps learning.

        Every bust is counted in Brain 1 (``paper.resets``) and logged, so a
        reset can never hide a loss: the dashboard and reports show how many
        times the book blew up.
        """
        if (self.cfg.mode != "paper" or not self.cfg.paper_auto_reset
                or not self.risk.halted):
            return None
        reason = self.risk.state.get("halt_reason", "")
        results: List[StepResult] = []
        for symbol, position in self.brain.b1.load_positions().items():
            price = prices.get(symbol, position.entry_price)
            signal = Signal(0, 0.0, "paper reset after kill switch", {}, position.regime)
            results.append(self._close_position(
                symbol, position, self._genome_for_position(position), "paper_reset",
                price, ts, signal, prices))
        busted_at = self.broker.equity(prices)
        self.broker.reset()
        resets = int(self.brain.b1.get_state("paper.resets", 0) or 0) + 1
        self.brain.b1.set_state("paper.resets", resets)
        history = list(self.brain.b1.get_state("paper.reset_log", []) or [])
        history.append({"ts": ts, "equity": round(busted_at, 4), "reason": reason})
        self.brain.b1.set_state("paper.reset_log", history[-200:])
        self.brain.b1.log_event(
            "paper_reset",
            f"paper bust #{resets}: equity {busted_at:,.2f} after '{reason}'; "
            f"book reset to {self.cfg.start_cash:,.2f}",
            {"resets": resets, "equity": busted_at}, level="WARNING")
        self.brain.b1.record_equity(ts, self.broker.cash, self.broker.cash, 0.0)
        self.risk.resume()
        self.risk.fresh_book()
        results.append(StepResult(ts, 0.0, self.broker.cash, "paper_reset",
                                  f"bust #{resets} at {busted_at:,.2f}; reset to "
                                  f"{self.cfg.start_cash:,.2f}", symbol=self.cfg.symbol))
        return CycleResult(ts, self.broker.cash, results)

    def latest_price(self, symbol: str) -> Optional[float]:
        """Last traded price, if the data source has a live quote.

        Synthetic data has no "now" between bars, so the guard stays idle
        there rather than inventing a price.
        """
        source = getattr(self.provider, "inner", self.provider)
        quote = getattr(source, "latest_price", None)
        if quote is None:
            return None
        return quote(symbol)

    def _intrabar_guard(self, now: int, prices: Dict[str, float]) -> List[StepResult]:
        """Between bar closes, exit any position whose stop or target the live
        price has crossed, at that live price."""
        results: List[StepResult] = []
        for symbol, position in self.brain.b1.load_positions().items():
            try:
                price = self.latest_price(symbol)
            except Exception as exc:  # a missing quote must not stop the loop
                log.warning("intrabar guard: no price for %s: %s", symbol, exc)
                continue
            if not price or price <= 0:
                continue
            long = position.qty > 0
            reason = None
            if self._liquidated(position, price, price):
                reason, price = "liquidation", float(position.liq_price)
            elif position.stop is not None and (price <= position.stop if long else price >= position.stop):
                locked = position.stop > position.entry_price if long else position.stop < position.entry_price
                reason = "trailing_stop" if locked else "stop_loss"
            elif position.take_profit is not None and (
                    price >= position.take_profit if long else price <= position.take_profit):
                reason = "take_profit"
            if not reason:
                continue
            genome = self._genome_for_position(position)
            marks = dict(prices)
            marks[symbol] = price
            signal = Signal(0, 0.0, f"intrabar guard: {reason} at {price:,.2f}", {},
                            position.regime)
            self.brain.b1.log_event("intrabar_exit", f"{symbol}: {reason} at {price:,.2f}",
                                    {"stop": position.stop, "target": position.take_profit})
            results.append(self._close_position(symbol, position, genome, reason, price,
                                                now, signal, marks))
        return results

    # ------------------------------------------------------------------
    EXPLORE_TAG = "explore "

    def _may_explore(self) -> bool:
        if self.cfg.mode != "paper" or not self.cfg.paper_explore:
            return False
        held = self.brain.b1.load_positions()
        exploring = sum(1 for sym in held
                        if str(self.brain.b1.get_state(f"agent.open_reason:{sym}", "") or "")
                        .startswith(self.EXPLORE_TAG))
        return exploring < self.cfg.explore_slots and len(held) < self.cfg.max_open_positions

    def _explorers(self) -> List[Genome]:
        """The best other strategies evolution has found (by hold-out score).

        When the champion stands aside, paper mode lets one of these take a
        small trade instead of the agent learning nothing: every such trade is
        live evidence about a strategy the champion is not, and it feeds the
        same memory and reports. Cached per generation.
        """
        gen = self.brain.b1.last_generation()
        cache = getattr(self, "_explorer_cache", None)
        if cache and cache[0] == (gen, self.champion.id):
            return cache[1]
        out, seen = [], {self.champion.id}
        for rec in self.brain.b1.top_genomes(40):
            if rec["id"] in seen or rec.get("status") == "champion":
                continue
            seen.add(rec["id"])
            # Genes untouched: the position must point back at this exact
            # genome (by id) so its exits keep following its own rules.
            out.append(Genome.from_dict(rec["genes"], rec["generation"], "explorer"))
            if len(out) >= self.cfg.explore_pool:
                break
        self._explorer_cache = ((gen, self.champion.id), out)
        return out

    def _explore(self, symbol: str, candles: List[Candle], i: int, equity: float,
                 open_count: int, history, prices) -> Optional[StepResult]:
        for g in self._explorers():
            frame = rules.compute_frame(g, candles, min_edge=rules.min_edge_for(self.cfg))
            sig = rules.signal_at(g, frame, i)
            if sig.direction == 0:
                continue
            sig = dataclasses.replace(sig, reason=f"{self.EXPLORE_TAG}{g.id[:8]}: {sig.reason}")
            # One attempt per market per bar: the first alternative with a
            # signal gets the risk check (and the memory veto) like any entry.
            return self._consider_entry(symbol, g, frame, i, sig, equity, open_count,
                                        history=history, prices=prices,
                                        size_scale=self.cfg.explore_size_mult)
        return None

    def _consider_entry(
        self, symbol: str, genome: Genome, frame: rules.Frame, i: int,
        signal: Signal, equity: float, open_positions: int = 0,
        history: Optional[Dict[str, List[Candle]]] = None,
        prices: Optional[Dict[str, float]] = None,
        size_scale: float = 1.0,
    ) -> StepResult:
        candle = frame.candles[i]
        if signal.direction == 0:
            self.brain.b1.record_decision(
                candle.ts, symbol, "flat", signal, genome.id, executed=False
            )
            return StepResult(candle.ts, candle.close, equity, "flat", signal.reason,
                              symbol=symbol, signal=signal)

        if self.metafilter is not None:
            from .strategy.metafilter import entry_features
            feats = entry_features(genome, frame, i, signal,
                                   rules.round_trip_cost(self.cfg.fee_bps, self.cfg.slippage_bps))
            expected = self.metafilter.score(feats) if self.metafilter.applies(feats) else None
            if expected is not None and expected < self.metafilter.threshold:
                self.brain.b1.record_decision(
                    candle.ts, symbol, "veto:metafilter", signal, genome.id, executed=False)
                return StepResult(
                    candle.ts, candle.close, equity, "veto:metafilter",
                    f"meta-filter vetoed: expected {expected * 100:+.3f}% "
                    f"< {self.metafilter.threshold * 100:+.3f}% ({signal.reason})",
                    symbol=symbol, signal=signal)

        radar_mult = 1.0
        if self.radar is not None:
            view = self.radar.assess()
            if view.block:
                self.brain.b1.record_decision(
                    candle.ts, symbol, "veto:radar", signal, genome.id, executed=False)
                return StepResult(candle.ts, candle.close, equity, "veto:radar",
                                  f"radar: {view.block}", symbol=symbol, signal=signal)
            radar_mult = view.size_mult

        bias = self.brain.advice(symbol, signal)
        if bias.vetoes(signal.direction):
            self.brain.b1.record_decision(
                candle.ts, symbol, "veto:memory", signal, genome.id, executed=False
            )
            note = bias.notes[0] if bias.notes else "similar setups lost money"
            return StepResult(
                candle.ts, candle.close, equity, "veto:memory",
                f"memory vetoed the entry - {note}",
                symbol=symbol, signal=signal, bias=bias,
            )

        entry_hint = candle.close
        probe = rules.is_probe(signal)
        stop, take_profit = rules.initial_stops(genome, frame, i, entry_hint, signal.direction,
                                                probe=probe)
        decision = self.risk.check_entry(
            equity=equity,
            cash=self.broker.cash,
            price=entry_hint,
            stop=stop,
            signal=signal,
            risk_scale=float(genome.genes["risk_scale"]),
            size_mult=bias.size_mult * radar_mult * rules.probe_size_mult(genome, signal) * size_scale,
            now_ms=candle.ts,
            symbol=symbol,
            open_positions=open_positions,
            # Five majors move together, so three "diversified" positions can be
            # one leveraged bet on crypto beta. The risk manager needs the price
            # history to see that, and the notional held to know how far in it
            # already is.
            price_history=history,
            holdings=self._notional_held(prices or {}),
            used_margin=self._margin_used(),
        )
        if not decision.approved:
            # Keep *why* the risk manager refused next to the signal: "veto:risk"
            # alone cannot tell a cluster cap from a cooldown or a daily limit.
            self.brain.b1.record_decision(
                candle.ts, symbol, "veto:risk",
                dataclasses.replace(signal, reason=f"{decision.reason} | {signal.reason}"),
                genome.id, executed=False,
            )
            return StepResult(
                candle.ts, candle.close, equity, "veto:risk", decision.reason,
                symbol=symbol, signal=signal, bias=bias,
            )

        side = "buy" if signal.direction > 0 else "sell"
        fill = self.broker.market_order(side, decision.qty, entry_hint, candle.ts, symbol)
        # Record what the exchange actually filled, never what we asked for. A
        # step-rounded or partially filled live order leaves the real balance
        # smaller than the request, and a position built from the request would
        # size every later stop, exit and risk check against inventory that does
        # not exist - and the exit order would then be rejected outright.
        filled_qty = abs(getattr(fill, "qty", decision.qty) or 0.0)
        if filled_qty <= 0:
            self.brain.b1.log_event(
                "fill_empty", f"{symbol}: order returned no fill; standing aside",
                {"requested": decision.qty}, level="WARNING")
            self.brain.b1.record_decision(
                candle.ts, symbol, "open:unfilled", signal, genome.id, executed=False)
            return StepResult(
                candle.ts, candle.close, equity, "open:unfilled",
                "order returned no fill", symbol=symbol, signal=signal, bias=bias)
        if abs(filled_qty - decision.qty) > decision.qty * 1e-6:
            self.brain.b1.log_event(
                "fill_partial",
                f"{symbol}: filled {filled_qty:.8f} of {decision.qty:.8f} requested",
                {"requested": decision.qty, "filled": filled_qty}, level="WARNING")
        stop, take_profit = rules.initial_stops(genome, frame, i, fill.price, signal.direction,
                                                probe=probe)
        position = Position(
            symbol=symbol,
            qty=filled_qty * signal.direction,
            entry_price=fill.price,
            entry_ts=candle.ts,
            stop=stop,
            take_profit=take_profit,
            genome_id=genome.id,
            regime=signal.regime,
        )
        if self.cfg.margin_mode:
            lev = getattr(decision, "leverage", 0.0) or self.cfg.leverage
            position.leverage = lev
            position.margin = filled_qty * fill.price / lev
            move = 1.0 / lev - self.cfg.maintenance_margin_rate
            position.liq_price = fill.price * (1.0 - move if signal.direction > 0 else 1.0 + move)
        self.brain.b1.save_position(symbol, position)
        self.brain.b1.set_state(f"agent.open_reason:{symbol}",
                                f"{signal.reason} | memory {bias.describe()}")
        self.brain.b1.record_decision(
            candle.ts, symbol, f"open:{position.side}", signal, genome.id, executed=True
        )
        return StepResult(
            candle.ts, candle.close, equity, f"open:{position.side}",
            f"opened {position.side} {abs(position.qty):.6f} at {fill.price:,.2f} "
            f"(stop {stop or 0:,.2f}, target {take_profit or 0:,.2f}; {bias.describe()})",
            symbol=symbol, signal=signal, bias=bias,
        )

    # ------------------------------------------------------------------
    def _maybe_maintenance(
        self, steps: int, history: Dict[str, List[Candle]], cycle: "CycleResult"
    ) -> List[str]:
        """Sleep and dream: consolidate memories, then evolve."""
        lessons: List[str] = self._absorb_shared_lessons()
        if self.cfg.consolidate_every_steps and steps % self.cfg.consolidate_every_steps == 0:
            written = self.brain.consolidate(self.reflector)
            lessons = [l.text for l in written]
        # A fresh brain trades the bootstrap archetype until evolution first runs.
        # Waiting a full interval for that (24 bars = 4 days on 4h) means days of
        # trading a genome nobody selected, so the first generation runs at once.
        never_evolved = self.brain.b1.last_generation() == 0
        if self.cfg.evolve_every_steps and (steps % self.cfg.evolve_every_steps == 0 or never_evolved):
            reports = self.engine.evolve(history)
            if reports:
                cycle.generation = reports[-1]
                if any(r.promoted for r in reports):
                    self.refresh_champion()
        return lessons

    def _absorb_shared_lessons(self) -> List[str]:
        """Pull in what the orchestrator learned from the other agents.

        The orchestrator never writes into this agent's databases (they belong
        to this process); it drops a file and the agent ingests it here, then
        renames it so each batch is learned once. The lessons enter Brain 2 as
        ordinary evidence, so they shape the memory bias exactly as much as
        their sample counts justify - no more.
        """
        from .orchestrator import LESSONS_FILE
        path = self.cfg.root / LESSONS_FILE
        if not path.exists():
            return []
        try:
            items = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("ignoring unreadable %s: %s", path.name, exc)
            items = []
        finally:
            try:
                path.replace(path.with_suffix(".consumed"))
            except OSError:
                pass
        lessons = [
            Lesson(text=str(i["text"]), kind=str(i.get("kind", "regime")),
                   weight=float(i.get("weight", 1.0)), meta=dict(i.get("meta") or {}))
            for i in (items if isinstance(items, list) else [])
            if isinstance(i, dict) and str(i.get("text", "")).strip()
        ]
        if lessons:
            self.brain.b2.remember_many(lessons)
            self.brain.b1.log_event("orchestrator", f"learned {len(lessons)} cross-agent lesson(s)")
        return [l.text for l in lessons]

    # ------------------------------------------------------------------
    def run(self, max_steps: Optional[int] = None, on_step=None) -> List[CycleResult]:
        """Run autonomously until stopped (or ``max_steps`` cycles).

        A cycle is one pass over the whole universe, so ``max_steps`` counts
        polls, not symbols.
        """
        self._install_signal_handlers()
        lock = _acquire_lock(self.cfg)
        self.brain.b1.log_event(
            "start",
            f"agent started in {self.cfg.mode} mode on "
            f"{', '.join(self.cfg.symbol_list)} {self.cfg.timeframe} "
            f"via {getattr(self.provider, 'name', 'provider')}",
            {"config": self.cfg.to_dict()},
        )
        self._reconcile_book()
        # A bounded run returns every cycle; an endless one keeps only the
        # recent ones. Appending forever grew memory by every signal and
        # result of every 20-second poll for as long as the agent lived.
        cycles: "Deque[CycleResult] | List[CycleResult]" = (
            [] if max_steps is not None else collections.deque(maxlen=500))
        done = 0
        failures = 0
        try:
            while not self._stop and (max_steps is None or done < max_steps):
                started = time.time()
                if self.kill_requested():
                    self.flatten_and_stop("KILL file found")
                    break
                try:
                    cycle = self.cycle()
                    failures = 0
                    cycles.append(cycle)
                    done += 1
                    for result in cycle.results:
                        log.info(result.line())
                    if on_step:
                        on_step(cycle)
                except Exception as exc:  # keep the loop alive; record everything
                    failures += 1
                    log.exception("cycle failed: %s", exc)
                    self.brain.b1.log_event("step_error", str(exc), level="ERROR")
                    if failures >= 10:
                        self.brain.b1.log_event(
                            "stop", "10 consecutive failures, stopping", level="ERROR"
                        )
                        break
                    time.sleep(min(300.0, 2.0**failures))
                if max_steps is not None and done >= max_steps:
                    break
                elapsed = time.time() - started
                self._sleep(max(0.0, self.cfg.poll_seconds - elapsed))
        finally:
            self.brain.b1.log_event("stop", f"agent stopped after {done} cycles")
            _release_lock(lock)
        return list(cycles)

    def kill_requested(self) -> bool:
        """An operator-owned emergency stop: create ``<data_dir>/KILL``."""
        from pathlib import Path
        return (Path(self.cfg.data_dir) / "KILL").exists()

    def flatten_and_stop(self, why: str) -> List[StepResult]:
        """Close every open position at market and stop the loop."""
        results: List[StepResult] = []
        now = int(time.time() * 1000)
        for symbol, position in self.brain.b1.load_positions().items():
            try:
                price = self.latest_price(symbol) or position.entry_price
                signal = Signal(0, 0.0, f"kill switch: {why}", {}, position.regime)
                results.append(self._close_position(
                    symbol, position, self._genome_for_position(position), "kill_switch",
                    price, now, signal))
            except Exception as exc:  # keep trying the rest; report loudly
                log.error("kill switch could not close %s: %s", symbol, exc)
                self.brain.b1.log_event("kill_error", f"{symbol}: {exc}", level="ERROR")
        self.risk.halt(f"kill switch: {why}")
        self.brain.b1.log_event("kill", f"flattened {len(results)} positions: {why}", level="ERROR")
        self._stop = True
        return results

    def _notional_held(self, prices: Dict[str, float]) -> Dict[str, float]:
        """Current exposure per market, in quote currency.

        In margin mode the exposure caps are expressed in margin (money at
        stake), so this returns margin per market; a position opened before
        margin mode counts at its full 1x notional.
        """
        positions = self.brain.b1.load_positions().items()
        if self.cfg.margin_mode:
            return {symbol: (p.margin if p.margin > 0 else abs(p.qty) * p.entry_price)
                    for symbol, p in positions}
        return {symbol: abs(p.qty) * prices.get(symbol, p.entry_price) for symbol, p in positions}

    def _margin_used(self) -> float:
        if not self.cfg.margin_mode:
            return 0.0
        return sum(p.margin if p.margin > 0 else abs(p.qty) * p.entry_price
                   for p in self.brain.b1.load_positions().values())

    @staticmethod
    def _liquidated(position: Position, low: float, high: float) -> bool:
        if not position.liq_price:
            return False
        return low <= position.liq_price if position.qty > 0 else high >= position.liq_price

    def _apply_funding(self, now: int, prices: Dict[str, float]) -> None:
        """Charge or credit perpetual funding at each 00/08/16 UTC boundary.

        A position pays ``qty * price * rate`` at every boundary it was open
        across: positive rates make longs pay and shorts receive. The amount
        moves the wallet now and is subtracted from the trade's P&L at close.
        """
        if not self.cfg.funding_enabled or not hasattr(self.broker, "adjust_cash"):
            return
        period = 8 * 3_600_000
        last = self.brain.b1.get_state(FUNDING_KEY)
        if last is None:
            self.brain.b1.set_state(FUNDING_KEY, now // period * period)
            return
        boundary = int(last) + period
        if boundary > now:
            return
        positions = self.brain.b1.load_positions()
        while boundary <= now:
            for symbol, p in positions.items():
                if p.entry_ts >= boundary:
                    continue
                rate = self._funding_rate(symbol)
                pay = p.qty * prices.get(symbol, p.entry_price) * rate
                p.funding += pay
                self.broker.adjust_cash(-pay, f"funding {symbol} {rate * 100:+.4f}%")
            last, boundary = boundary, boundary + period
        for symbol, p in positions.items():
            self.brain.b1.save_position(symbol, p)
        self.brain.b1.set_state(FUNDING_KEY, last)

    def _funding_rate(self, symbol: str) -> float:
        getter = getattr(self.provider, "funding_rate", None)
        if getter is not None:
            try:
                rate = getter(symbol)
                if rate is not None:
                    return float(rate)
            except Exception as exc:  # fall back to the configured rate
                log.warning("funding rate for %s unavailable: %s", symbol, exc)
        return self.cfg.funding_rate_8h

    def _reconcile_book(self) -> None:
        """Trust the exchange over our own records before trading anything.

        A process that died mid-order, or a partial fill, leaves the local book
        disagreeing with reality - and every risk limit downstream is computed
        from that book. Checking once at startup is cheap; discovering the drift
        through a rejected order is not.
        """
        try:
            report = self.broker.reconcile()
        except Exception as exc:  # never let a bookkeeping check stop the agent
            log.warning("could not reconcile the book: %s", exc)
            self.brain.b1.log_event("reconcile_error", str(exc), level="WARNING")
            return
        if getattr(report, "corrected", None):
            log.warning("book corrected against the exchange: %s", report.corrected)

    def _sleep(self, seconds: float) -> None:
        deadline = time.time() + seconds
        while not self._stop and time.time() < deadline:
            time.sleep(min(0.5, max(0.0, deadline - time.time())))

    def _install_signal_handlers(self) -> None:
        def handler(signum, _frame):
            log.info("received signal %s, finishing the current step and stopping", signum)
            self._stop = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):  # not the main thread
                pass

    # ------------------------------------------------------------------
    def status(self) -> Dict[str, Any]:
        prices: Dict[str, float] = {}
        for symbol in self.cfg.symbol_list:
            rows = self.brain.b1.load_candles(symbol, self.cfg.timeframe, 1)
            if rows:
                prices[symbol] = rows[-1].close
        positions = self.brain.b1.load_positions()
        champion = self.engine.champion_record()
        return {
            "mode": self.cfg.mode,
            "symbols": self.cfg.symbol_list,
            "timeframe": self.cfg.timeframe,
            "provider": getattr(self.provider, "name", "unknown"),
            "broker": getattr(self.broker, "name", "unknown"),
            "prices": prices,
            "cash": self.broker.cash,
            "equity": self.broker.equity(prices) if prices else self.broker.cash,
            "steps": self.brain.b1.get_state(STEP_COUNT_KEY, 0),
            "positions": {
                symbol: {
                    "side": position.side,
                    "qty": position.qty,
                    "entry": position.entry_price,
                    "stop": position.stop,
                    "take_profit": position.take_profit,
                    "unrealized_pct": (
                        position.unrealized_pct(prices[symbol]) if symbol in prices else 0.0
                    ),
                }
                for symbol, position in positions.items()
            },
            "risk": self.risk.snapshot(),
            "champion": (
                {
                    "id": champion["id"],
                    "generation": champion["generation"],
                    "oos_fitness": champion["oos_fitness"],
                    "description": Genome.from_dict(champion["genes"]).describe(),
                }
                if champion
                else None
            ),
            "memory": self.brain.snapshot(),
        }


# ----------------------------------------------------------------------
def _fmt_ts(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts / 1000)) if ts else "----"


class _AgentLock:
    """An OS-level exclusive lock on ``cfg.lock_path``.

    A PID written into a file is not enough: when an agent is killed the file
    stays behind, Windows hands that PID to some unrelated process, and the
    agent then refuses to start "because another agent is running" - forever.
    An OS lock (``msvcrt.locking`` / ``fcntl.flock``) is released by the
    kernel the moment the holding process dies, however it dies. The PID is
    still written into the file, for humans.
    """

    def __init__(self, path) -> None:
        self.path = path
        self.fh = None

    def acquire(self) -> "_AgentLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                fh.seek(0)
                holder = fh.read().strip() or "?"
            except OSError:  # Windows: the holder's locked byte cannot be read
                holder = "?"
            fh.close()
            raise RuntimeError(
                f"another agent is already running (pid {holder}); lock at {self.path}")
        fh.seek(0)
        fh.truncate()
        # Byte 0 is the locked byte on Windows; the PID goes after it so
        # writing it never touches the locked region's semantics.
        fh.write(f" {os.getpid()}")
        fh.flush()
        self.fh = fh
        return self

    def release(self) -> None:
        fh, self.fh = self.fh, None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:  # pragma: no cover - best effort
            pass
        # The file is deliberately left in place. Unlinking it after unlocking
        # lets a waiting process lock the old inode while a third creates and
        # locks a new file at the same path: two agents on one brain.
        fh.close()


def _acquire_lock(cfg: Config) -> _AgentLock:
    """Refuse to run two agents against one set of brains."""
    return _AgentLock(cfg.lock_path).acquire()


def _release_lock(lock) -> None:
    if isinstance(lock, _AgentLock):
        lock.release()


def _pid_alive(pid: int) -> bool:
    """Is this PID still running?

    ``os.kill(pid, 0)`` is the POSIX idiom, but on Windows ``os.kill`` calls
    TerminateProcess for any signal other than the console-control ones - it
    would kill whatever process now holds a stale PID from the lockfile rather
    than merely asking about it. Windows gets an OpenProcess probe instead.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


def _pid_alive_windows(pid: int) -> bool:  # pragma: no cover - platform specific
    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True  # can't tell; assume alive rather than stomp a live agent
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)
