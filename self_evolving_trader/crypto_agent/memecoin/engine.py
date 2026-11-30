"""Paper sniper for new pump.fun coins (agent 10).

Feed-agnostic: it consumes PumpPortal-style messages through ``on_event`` and
a clock through ``tick``, so the live websocket runner and the tests drive the
same code. Everything is simulated - no wallet, no transactions:

* entries/exits are decided by ``strategy`` and fill ``latency_ms`` later at
  the curve state of that moment, through the bonding-curve math with the
  1.25 % pump.fun fee on each side plus a priority fee per transaction;
* the book is kept in USD (SOL converted at the live SOL/USDT price) so it
  sits next to the other agents in Mission Control;
* every watched coin's first minutes are recorded, and the learner re-fits
  the rules on them every hour (``strategy.learn``).
"""
from __future__ import annotations

import json
import logging
import random
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..brain.hippocampus import Hippocampus
from ..core.types import Position, Signal
from ..core.types import Trade as BookTrade
from . import curve
from .memory import PumpMemory
from .strategy import Params, TokenTrace, entry_ok, exit_reason, features, learn, parse_event

log = logging.getLogger("crypto_agent.memecoin")

HEARTBEAT_KEY = "agent.heartbeat"
PARAMS_KEY = "pump.params"
BOOK_KEY = "pump.book"


@dataclass
class SniperConfig:
    start_cash: float = 100.0      # USD
    trade_usd: float = 20.0        # per coin
    max_positions: int = 5
    latency_ms: int = 1500         # decision -> fill (home PC + websocket + RPC)
    prio_sol: float = 0.0003       # priority/network fee per transaction
    watch_s: float = 300.0         # how long a new coin is followed and recorded
    max_watched: int = 400
    learn_every_s: float = 10800.0  # every 3 h: an hour of coins is too little to re-fit on
    learn_window_h: float = 24.0
    bust_pct: float = 0.10         # paper reset when equity falls below 10 % of start
    seed: int = 101
    # "solana": decode pump.fun's own events from a Solana RPC websocket (free,
    # every trade); "pumpportal": PumpPortal's stream (trades need a funded key).
    feed: str = "solana"
    rpc_ws: str = "wss://api.mainnet-beta.solana.com"
    # Parallel identical subscriptions, de-duplicated by transaction: the public
    # RPC drops each connection every minute or two, and the second one covers
    # the reconnect gap (so held coins are never blind).
    feed_connections: int = 2
    learn_in_subprocess: bool = True   # never replay thousands of coins on the live loop

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SniperConfig":
        names = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in (d or {}).items() if k in names})


@dataclass
class Held:
    mint: str
    symbol: str
    tokens: float
    sol_cost: float        # SOL in + priority fee
    usd_cost: float
    fill_ms: int
    best: float = -1.0
    params_id: str = ""
    features: Dict[str, float] = field(default_factory=dict)
    last_vsol: float = 0.0     # last curve state seen, to survive a restart
    last_vtok: float = 0.0
    tokens0: float = 0.0       # bought; ``tokens`` is what is left after a partial take
    sold_sol: float = 0.0      # proceeds of partial sells so far
    sold_usd: float = 0.0
    fee_sol: float = 0.0
    took: bool = False         # partial take done: the rest is a runner

    def cost_left_sol(self) -> float:
        base = self.tokens0 or self.tokens
        return self.sol_cost * (self.tokens / base) if base else self.sol_cost


class SniperEngine:
    def __init__(self, data_dir: Path, cfg: SniperConfig, sol_usd: float = 0.0) -> None:
        self.cfg = cfg
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.b1 = Hippocampus(self.dir / "brain1_episodic.sqlite3")
        # The learner runs in a worker thread (so the feed never stalls), and
        # touches this database too: allow cross-thread use, serialised by a lock.
        self.lab = sqlite3.connect(str(self.dir / "pump_lab.sqlite3"), timeout=10,
                                   check_same_thread=False)
        self._lab_lock = threading.Lock()
        self.lab.execute("CREATE TABLE IF NOT EXISTS traces (mint TEXT PRIMARY KEY, created_ms INTEGER, "
                         "n INTEGER, data TEXT)")
        self.lab.execute("CREATE INDEX IF NOT EXISTS idx_traces_created ON traces(created_ms)")
        self.lab.commit()
        self.params = Params.from_dict(self.b1.get_state(PARAMS_KEY) or {})
        book = self.b1.get_state(BOOK_KEY) or {}
        self.cash = float(book.get("cash", cfg.start_cash))
        self.held: Dict[str, Held] = {m: Held(**h) for m, h in (book.get("held") or {}).items()}
        self.traces: Dict[str, TokenTrace] = {}
        self.entered: set = set(self.held)
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.sol_usd = sol_usd
        self.memory = PumpMemory(self.dir / "brain2_semantic.sqlite3")
        if len(self.memory) == 0:
            self._backfill_memory()
        # Learn right away on start-up when there are enough recorded coins,
        # instead of waiting an hour with rules that may already be beaten.
        self.last_learn = 0.0
        self.rng = random.Random(cfg.seed)
        self._last_equity_ms = 0

    # ---------------------------------------------------------------- feed
    def on_event(self, msg: Dict[str, Any], now_ms: int) -> List[str]:
        """Process one message; returns mints the feed should subscribe to."""
        mint = msg.get("mint")
        if not mint:
            return []
        trace = self.traces.get(mint)
        if msg.get("txType") == "create":
            if trace is not None or len(self.traces) >= self.cfg.max_watched:
                return []
            tr = parse_event(msg, now_ms)
            if tr is None:
                return []
            trace = TokenTrace(mint, str(msg.get("symbol") or mint[:6]),
                               str(msg.get("traderPublicKey", "")), now_ms, [tr])
            self.traces[mint] = trace
            return [mint]
        if trace is None:
            h = self.held.get(mint)
            if h is None:
                return []
            # Held across a restart: rebuild a minimal trace from the stored
            # curve state so exits keep working.
            trace = self._revive(h, now_ms)
        tr = parse_event(msg, now_ms, trace.last)
        if tr is None:
            return []
        self._fill_pending(mint, now_ms)          # fills at the state *before* this trade
        trace.add(tr)
        if mint in self.held:
            self.held[mint].last_vsol, self.held[mint].last_vtok = tr.vsol, tr.vtok
            self._check_exit(mint, now_ms)
        elif mint not in self.entered and mint not in self.pending:
            self._check_entry(mint, now_ms)
        return []

    def _revive(self, h: Held, now_ms: int) -> TokenTrace:
        from .strategy import Trade as Tr
        tr = TokenTrace(h.mint, h.symbol, "", h.fill_ms,
                        [Tr(now_ms, "buy", "", 0.0, h.last_vsol, h.last_vtok)])
        self.traces[h.mint] = tr
        return tr

    def held_mints(self) -> List[str]:
        return list(self.held)

    def tick(self, now_ms: int) -> List[str]:
        """Clock: matured fills, time/idle exits, expiry, equity. Returns mints to unsubscribe."""
        for mint, h in self.held.items():
            if mint not in self.traces and h.last_vsol > 0:
                self._revive(h, now_ms)
        for mint in list(self.pending):
            self._fill_pending(mint, now_ms)
        for mint in list(self.held):
            if mint not in self.pending:
                self._check_exit(mint, now_ms)
        dropped = []
        for mint, trace in list(self.traces.items()):
            if (now_ms - trace.created_ms) / 1000.0 > self.cfg.watch_s and mint not in self.held \
                    and mint not in self.pending:
                self._archive(trace)
                del self.traces[mint]
                self.entered.discard(mint)
                dropped.append(mint)
        if now_ms - self._last_equity_ms >= 10_000:
            self._last_equity_ms = now_ms
            self._mark(now_ms)
        return dropped

    # ---------------------------------------------------------------- rules
    def _check_entry(self, mint: str, now_ms: int) -> None:
        trace = self.traces[mint]
        f = features(trace, len(trace.trades), now_ms)
        if f["age_s"] > self.params.max_age_s or not entry_ok(f, self.params):
            return
        self.entered.add(mint)    # one shot per coin, as in the replay
        sig = Signal(1, f["momentum"], self._why(f), f, "pump")
        allow, size_mult, note = self.memory.judge(f)
        if not allow:
            self.b1.record_decision(now_ms, trace.symbol, "veto:memory",
                                    Signal(1, f["momentum"], f"memória: {note} | {sig.reason}", f, "pump"),
                                    self.params.id, False)
            return
        busy = len(self.held) + sum(1 for p in self.pending.values() if p["side"] == "buy")
        if busy >= self.cfg.max_positions:
            self.b1.record_decision(now_ms, trace.symbol, "veto:risk",
                                    Signal(1, f["momentum"], f"already holding {busy} positions "
                                           f"(cap {self.cfg.max_positions}) | {sig.reason}", f, "pump"),
                                    self.params.id, False)
            return
        usd = min(self.cfg.trade_usd * size_mult, self.cash)
        if usd < 1.0 or self.sol_usd <= 0:
            return
        self.pending[mint] = {"side": "buy", "due": now_ms + self.cfg.latency_ms, "usd": usd,
                              "features": f, "reason": f"{sig.reason}; {note}"}
        self.b1.record_decision(now_ms, trace.symbol, "open:long", sig, self.params.id, True)

    def _check_exit(self, mint: str, now_ms: int) -> None:
        h, trace = self.held[mint], self.traces.get(mint)
        if trace is None or mint in self.pending:
            return
        last = trace.last
        value = curve.sell_sol(last.vsol, last.vtok, h.tokens) - self.cfg.prio_sol
        pnl = value / h.cost_left_sol() - 1.0     # per unit still held
        h.best = max(h.best, pnl)
        dev = any(t.side == "sell" and t.trader == trace.creator for t in trace.trades)
        reason = exit_reason(pnl, h.best, (now_ms - h.fill_ms) / 1000.0,
                             (now_ms - last.t) / 1000.0, dev, self.params, h.took)
        if reason == "take_partial":
            self.pending[mint] = {"side": "sell", "due": now_ms + self.cfg.latency_ms,
                                  "reason": reason, "frac": self.params.take_frac}
        elif reason:
            self.pending[mint] = {"side": "sell", "due": now_ms + self.cfg.latency_ms, "reason": reason}

    def _fill_pending(self, mint: str, now_ms: int) -> None:
        order = self.pending.get(mint)
        trace = self.traces.get(mint)
        if not order or now_ms < order["due"] or trace is None:
            return
        del self.pending[mint]
        state = trace.last
        if order["side"] == "buy":
            usd = min(order["usd"], self.cash)
            sol_in = usd / self.sol_usd - self.cfg.prio_sol
            tokens = curve.buy_tokens(state.vsol, state.vtok, sol_in)
            if tokens <= 0:
                return
            self.cash -= usd
            self.held[mint] = Held(mint, trace.symbol, tokens, sol_in + self.cfg.prio_sol, usd,
                                   order["due"], params_id=self.params.id, features=order["features"],
                                   last_vsol=state.vsol, last_vtok=state.vtok, tokens0=tokens)
            self.b1.log_event("pump_buy", f"{trace.symbol}: bought {tokens:,.0f} for ${usd:.2f} "
                              f"({sol_in:.4f} SOL) - {order['reason']}", {"mint": mint})
        else:
            h = self.held[mint]
            frac = float(order.get("frac", 1.0))
            amount = h.tokens * frac if frac < 1.0 else h.tokens
            sol_out = max(0.0, curve.sell_sol(state.vsol, state.vtok, amount) - self.cfg.prio_sol)
            usd_out = sol_out * self.sol_usd
            self.cash += usd_out
            fee_sol = sol_out / (1 - curve.FEE) * curve.FEE + self.cfg.prio_sol
            if frac < 1.0:  # partial take: bank part of the pump, the rest rides on
                h.tokens -= amount
                h.sold_sol += sol_out
                h.sold_usd += usd_out
                h.fee_sol += fee_sol
                h.took = True
                self.b1.log_event("pump_partial", f"{h.symbol}: sold {frac * 100:.0f}% at "
                                  f"{(sol_out / (h.sol_cost * amount / (h.tokens0 or amount)) - 1) * 100:+.0f}% "
                                  f"for ${usd_out:.2f}; runner keeps {h.tokens:,.0f} tokens", {"mint": mint})
                self._persist()
                return
            self.held.pop(mint)
            tokens0 = h.tokens0 or h.tokens
            total_usd = h.sold_usd + usd_out
            pnl = total_usd - h.usd_cost
            fee_usd = (h.sol_cost * curve.FEE + h.fee_sol + fee_sol + self.cfg.prio_sol) * self.sol_usd
            reason = ("take_partial+" + order["reason"]) if h.took else order["reason"]
            self.b1.record_trade(BookTrade(
                symbol=h.symbol, side="long", qty=tokens0, entry_ts=h.fill_ms,
                entry_price=h.usd_cost / tokens0, exit_ts=order["due"],
                exit_price=total_usd / tokens0 if tokens0 else 0.0, pnl=pnl,
                pnl_pct=pnl / h.usd_cost if h.usd_cost else 0.0, fees=fee_usd,
                reason_open=json.dumps({k: round(v, 4) for k, v in h.features.items()}),
                reason_close=reason, genome_id=h.params_id, regime="pump"))
            self.memory.add_trade(h.symbol, h.features, pnl / h.usd_cost if h.usd_cost else 0.0,
                                  reason, order["due"], (order["due"] - h.fill_ms) / 1000.0)
            self.b1.log_event("pump_sell", f"{h.symbol}: {reason} after "
                              f"{(order['due'] - h.fill_ms) / 1000:.0f}s for {pnl:+.2f} USD "
                              f"({pnl / h.usd_cost * 100:+.1f}%)", {"mint": mint})
        self._persist()

    @staticmethod
    def _why(f: Dict[str, float]) -> str:
        return (f"age {f['age_s']:.0f}s, {f['buyers']:.0f} buyers, net {f['net_sol']:+.1f} SOL, "
                f"momentum {f['momentum'] * 100:+.0f}%, curve {f['vsol']:.0f} SOL")

    # ---------------------------------------------------------------- book
    def equity(self) -> float:
        value = 0.0
        for mint, h in self.held.items():
            t = self.traces.get(mint)
            if t is None:
                value += h.usd_cost * (h.cost_left_sol() / h.sol_cost if h.sol_cost else 1.0)
                continue
            sol = curve.sell_sol(t.last.vsol, t.last.vtok, h.tokens) - self.cfg.prio_sol
            value += max(0.0, sol) * self.sol_usd
        return self.cash + value

    def _mark(self, now_ms: int) -> None:
        eq = self.equity()
        self.b1.record_equity(now_ms, eq, self.cash, eq - self.cash)
        self.b1.set_state(HEARTBEAT_KEY, int(time.time() * 1000))
        self.b1.set_state("open_positions", {
            h.symbol: {"symbol": h.symbol, "qty": h.tokens, "entry_price": h.usd_cost / (h.tokens0 or h.tokens),
                       "entry_ts": h.fill_ms,
                       "stop": h.usd_cost / (h.tokens0 or h.tokens) * (1 - self.params.stop_loss),
                       "take_profit": h.usd_cost / (h.tokens0 or h.tokens) * (1 + self.params.take_profit),
                       "regime": "pump", "genome_id": h.params_id}
            for h in self.held.values()})
        if eq < self.cfg.start_cash * self.cfg.bust_pct and not self.pending:
            resets = int(self.b1.get_state("paper.resets", 0) or 0) + 1
            log_ = list(self.b1.get_state("paper.reset_log", []) or [])
            log_.append({"ts": now_ms, "equity": eq, "reason": "bankroll below 10%"})
            self.b1.set_state("paper.resets", resets)
            self.b1.set_state("paper.reset_log", log_)
            self.b1.log_event("paper_reset", f"pump bust #{resets} at ${eq:.2f}", level="WARNING")
            self.cash, self.held = self.cfg.start_cash, {}
            self._persist()

    def _persist(self) -> None:
        self.b1.set_state(BOOK_KEY, {"cash": self.cash,
                                     "held": {m: vars(h) for m, h in self.held.items()}})

    # ---------------------------------------------------------------- learning
    def _archive(self, trace: TokenTrace) -> None:
        if len(trace.trades) < 3 or not trace.creator:
            return  # dead on arrival, or a trace rebuilt after a restart (not a launch)
        with self._lab_lock:
            self.lab.execute("INSERT OR REPLACE INTO traces VALUES (?,?,?,?)",
                             (trace.mint, trace.created_ms, len(trace.trades), trace.to_json()))
            self.lab.commit()

    def load_traces(self, since_ms: int) -> List[TokenTrace]:
        with self._lab_lock:
            rows = self.lab.execute("SELECT data FROM traces WHERE created_ms >= ?", (since_ms,)).fetchall()
        return [TokenTrace.from_json(r[0]) for r in rows]

    def maybe_learn(self, now_ms: int, force: bool = False) -> Optional[Dict[str, Any]]:
        if not force and time.time() - self.last_learn < self.cfg.learn_every_s:
            return None
        self.last_learn = time.time()
        since = now_ms - int(self.cfg.learn_window_h * 3_600_000)
        with self._lab_lock:
            self.lab.execute("DELETE FROM traces WHERE created_ms < ?", (now_ms - 48 * 3_600_000,))
            self.lab.commit()
        knowledge = self.memory.reflect(self._closed_trades())
        if knowledge:
            self.b1.log_event("reflection", "pump memory: " + " | ".join(knowledge))
        if self.sol_usd <= 0:
            return {"skipped": "no SOL price yet"}
        size_sol = self.cfg.trade_usd / self.sol_usd - self.cfg.prio_sol
        if self.cfg.learn_in_subprocess:
            from .learn_job import run_in_subprocess
            out = run_in_subprocess(str(self.dir / "pump_lab.sqlite3"), since, self.params.to_dict(),
                                    size_sol, self.cfg.prio_sol, self.cfg.latency_ms,
                                    self.rng.randrange(1 << 30))
            if "skipped" in out:
                return out
            best, report = Params.from_dict(out["best"]), out["report"]
        else:
            traces = self.load_traces(since)
            if len(traces) < 200:
                return {"skipped": f"only {len(traces)} recorded coins"}
            best, report = learn(traces, self.params, size_sol, self.cfg.prio_sol, self.cfg.latency_ms, self.rng)
        gen = self.b1.last_generation() + 1
        hold = report.get("hold") or report["incumbent_hold"]
        self.b1.record_generation(gen, best.id, float(hold.get("mean", 0.0)),
                                  float(report["incumbent_hold"].get("mean", 0.0)), [best.id])
        if report["promoted"]:
            old = self.params.id
            self.params = best
            self.b1.set_state(PARAMS_KEY, best.to_dict())
            self.b1.save_genome(best.id, gen, best.to_dict(), float(report["fit"]["mean"]),
                                float(report["hold"]["mean"]), report["hold"], status="champion")
            if old != best.id:
                self.b1.set_genome_status(old, "retired")
            self.b1.log_event("champion", f"pump rules {best.id} promoted: hold-out "
                              f"{report['hold']['n']} trades, {report['hold']['mean'] * 100:+.1f}%/trade "
                              f"(incumbent {report['incumbent_hold']['mean'] * 100:+.1f}%)", report)
        else:
            self.b1.log_event("generation", f"pump gen {gen}: rules {self.params.id} kept "
                              f"({report.get('traces', '?')} coins replayed)", report)
        return report

    def _closed_trades(self) -> List[Dict[str, Any]]:
        out = []
        for t in self.b1.recent_trades(5000):
            try:
                f = json.loads(t.reason_open or "{}")
            except ValueError:
                f = {}
            if isinstance(f, dict) and f:
                out.append({"features": f, "pnl": t.pnl, "pnl_pct": t.pnl_pct,
                            "reason": t.reason_close, "symbol": t.symbol,
                            "exit_ts": t.exit_ts, "held_s": (t.exit_ts - t.entry_ts) / 1000.0})
        return out

    def _backfill_memory(self) -> None:
        """Teach Brain 2 everything already traded (the sniper ran before it had one)."""
        trades = sorted(self._closed_trades(), key=lambda t: t["exit_ts"])
        for t in trades:
            self.memory.add_trade(t["symbol"], t["features"], t["pnl_pct"], t["reason"],
                                  t["exit_ts"], t["held_s"])
        if trades:
            knowledge = self.memory.reflect(trades)
            self.b1.log_event("memory_backfill", f"pump memory learned {len(trades)} past trades: "
                              + " | ".join(knowledge))

    def close(self) -> None:
        self._persist()
        self.memory.close()
        self.lab.close()
        self.b1.close()
