"""The sniper's rules, shared by the live paper engine and the replay learner.

A new pump.fun coin is watched from its creation. It is bought only if, while
still young, it shows real demand (enough distinct buyers, net SOL flowing in,
price rising, creator not selling) and is not already far up the curve. A
held coin is sold the moment any exit fires - most importantly the quick
take-profit, which can close a trade seconds after entry.

Live trading and the learner call the same ``features`` / ``entry_ok`` /
``exit_reason`` functions, so what the learner optimises is what runs.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import curve

INITIAL_VSOL = 30.0  # virtual SOL a fresh pump.fun curve starts with


@dataclass
class Params:
    """The sniper's genome: entry filters and exit rules."""
    min_age_s: float = 4.0         # let the first block of bots finish
    max_age_s: float = 90.0        # young coins only
    min_buyers: int = 8            # distinct buying wallets
    min_net_sol: float = 2.0       # SOL bought minus SOL sold since launch
    max_vsol: float = 60.0         # do not chase coins far up the curve
    min_momentum: float = 0.08     # price up at least this much over the last 15 s
    take_profit: float = 0.30      # quick profit: sell at +30 % (can be seconds in)
    stop_loss: float = 0.15
    trail_arm: float = 0.15        # once +15 %, ...
    trail_drop: float = 0.10       # ... sell if it falls 10 % from its best
    time_stop_s: float = 180.0
    idle_exit_s: float = 45.0      # nobody trading it any more: get out
    max_momentum: float = 9.0      # do not buy a coin that already ran this much in 15 s
    take_frac: float = 0.0         # share sold at take_profit; the rest rides as a runner
    runner_drop: float = 0.3       # runner sold if it falls this much from its best ...
    runner_time_s: float = 300.0   # ... or after this long (it never goes back below cost)

    BOUNDS = {
        "min_age_s": (0.0, 30.0), "max_age_s": (20.0, 300.0), "min_buyers": (3, 40),
        "min_net_sol": (0.0, 15.0), "max_vsol": (35.0, 85.0), "min_momentum": (0.0, 0.6),
        "take_profit": (0.05, 1.5), "stop_loss": (0.05, 0.5), "trail_arm": (0.05, 0.8),
        "trail_drop": (0.03, 0.4), "time_stop_s": (20.0, 900.0), "idle_exit_s": (10.0, 180.0),
        "max_momentum": (0.2, 9.0), "take_frac": (0.0, 0.8), "runner_drop": (0.1, 0.8),
        "runner_time_s": (60.0, 900.0),
    }

    def to_dict(self) -> Dict[str, float]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Params":
        names = {f.name for f in dataclasses.fields(cls)}
        p = cls(**{k: v for k, v in (d or {}).items() if k in names})
        return p.clamped()

    def clamped(self) -> "Params":
        d = self.to_dict()
        for k, (lo, hi) in self.BOUNDS.items():
            d[k] = min(hi, max(lo, d[k]))
        d["min_buyers"] = int(round(d["min_buyers"]))
        return Params(**d)

    @property
    def id(self) -> str:
        blob = json.dumps(self.to_dict(), sort_keys=True).encode()
        return hashlib.sha1(blob).hexdigest()[:10]

    def mutate(self, rng: random.Random, strength: float = 0.25) -> "Params":
        d = self.to_dict()
        for k, (lo, hi) in self.BOUNDS.items():
            if rng.random() < 0.5:
                d[k] = d[k] + rng.gauss(0, strength * (hi - lo) / 2)
        return Params(**d).clamped()


@dataclass
class Trade:
    t: int            # ms
    side: str         # create | buy | sell
    trader: str
    sol: float
    vsol: float
    vtok: float


@dataclass
class TokenTrace:
    mint: str
    symbol: str
    creator: str
    created_ms: int
    trades: List[Trade] = field(default_factory=list)

    @property
    def last(self) -> Trade:
        return self.trades[-1]

    def add(self, tr: Trade) -> None:
        self.trades.append(tr)

    def to_json(self) -> str:
        return json.dumps({"mint": self.mint, "symbol": self.symbol, "creator": self.creator,
                           "created_ms": self.created_ms,
                           "trades": [[t.t, t.side, t.trader, round(t.sol, 6), t.vsol, t.vtok]
                                      for t in self.trades]})

    @classmethod
    def from_json(cls, s: str) -> "TokenTrace":
        d = json.loads(s)
        tr = cls(d["mint"], d.get("symbol", ""), d.get("creator", ""), int(d["created_ms"]))
        tr.trades = [Trade(int(a), b, c, float(e), float(f), float(g)) for a, b, c, e, f, g in d["trades"]]
        return tr


def parse_event(msg: Dict[str, Any], now_ms: int, prev: Optional[Trade] = None) -> Optional[Trade]:
    """One PumpPortal message -> Trade, or None if it is not a usable trade."""
    side = msg.get("txType")
    if side not in ("create", "buy", "sell"):
        return None
    try:
        vsol = float(msg["vSolInBondingCurve"])
        vtok = float(msg["vTokensInBondingCurve"])
    except (KeyError, TypeError, ValueError):
        return None
    if vsol <= 0 or vtok <= 0:
        return None
    sol = msg.get("solAmount")
    try:
        sol = float(sol) if sol is not None else None
    except (TypeError, ValueError):
        sol = None
    if sol is None:  # not in every message: infer from the reserve change
        base = prev.vsol if prev else INITIAL_VSOL
        sol = abs(vsol - base)
    return Trade(now_ms, side, str(msg.get("traderPublicKey", "")), sol, vsol, vtok)


# ---------------------------------------------------------------- rules
def features(trace: TokenTrace, upto: int, now_ms: int) -> Dict[str, float]:
    """Everything the entry rule looks at, from trades[0:upto] seen by now_ms."""
    trs = trace.trades[:upto]
    buyers = set()
    buy_sol = sell_sol = 0.0
    dev_sold = False
    for t in trs:
        if t.side in ("buy", "create"):
            if t.side == "buy":
                buyers.add(t.trader)
                buy_sol += t.sol
            elif t.sol > 0:
                buy_sol += t.sol  # creator's initial buy
        elif t.side == "sell":
            sell_sol += t.sol
            if t.trader == trace.creator:
                dev_sold = True
    last = trs[-1]
    p_now = curve.price(last.vsol, last.vtok)
    p_then = p_now
    for t in reversed(trs):
        if now_ms - t.t >= 15_000:
            p_then = curve.price(t.vsol, t.vtok)
            break
    else:
        p_then = curve.price(trs[0].vsol, trs[0].vtok)
    return {
        "age_s": (now_ms - trace.created_ms) / 1000.0,
        "buyers": float(len(buyers)),
        "net_sol": buy_sol - sell_sol,
        "vsol": last.vsol,
        "momentum": p_now / p_then - 1.0 if p_then > 0 else 0.0,
        "dev_sold": 1.0 if dev_sold else 0.0,
        "trades": float(len(trs)),
    }


def entry_ok(f: Dict[str, float], p: Params) -> bool:
    return (p.min_age_s <= f["age_s"] <= p.max_age_s and f["buyers"] >= p.min_buyers
            and f["net_sol"] >= p.min_net_sol and f["vsol"] <= p.max_vsol
            and p.min_momentum <= f["momentum"] <= p.max_momentum and not f["dev_sold"])


def exit_reason(pnl: float, best: float, held_s: float, idle_s: float, dev_sold: bool,
                p: Params, took: bool = False) -> Optional[str]:
    """pnl/best are net fractions (after fees) per unit still held.

    Before the take-profit the position is all-or-nothing. With ``take_frac``
    > 0 the take-profit sells only that share (``take_partial``) and the rest
    becomes a runner: it keeps riding the pump, is sold if it gives back
    ``runner_drop`` from its best or after ``runner_time_s``, and is never
    allowed to fall back below its cost (house money)."""
    if dev_sold:
        return "dev_sold"
    if took:
        if pnl <= max(0.0, best - p.runner_drop):
            return "runner_stop"
        if held_s >= p.runner_time_s:
            return "runner_time"
        if idle_s >= p.idle_exit_s:
            return "idle"
        return None
    if pnl >= p.take_profit:
        return "take_partial" if p.take_frac > 0 else "quick_profit"
    if pnl <= -p.stop_loss:
        return "stop_loss"
    if best >= p.trail_arm and pnl <= best - p.trail_drop:
        return "trailing_stop"
    if held_s >= p.time_stop_s:
        return "time_stop"
    if idle_s >= p.idle_exit_s:
        return "idle"
    return None


# ---------------------------------------------------------------- replay
def simulate(trace: TokenTrace, p: Params, size_sol: float, prio_sol: float,
             latency_ms: int = 1500) -> Optional[Dict[str, Any]]:
    """Replay one coin's recorded trades under ``p``.

    Same rules, curve math and fees as the live engine, and the same fill
    model: an order decided at time ``d`` fills at the curve state of time
    ``d + latency_ms`` (the last trade at or before it). Time-based exits fire
    in the gaps between trades, when they would have fired live.
    """
    trs = trace.trades
    entry_at = None
    for i in range(1, len(trs) + 1):
        f = features(trace, i, trs[i - 1].t)
        if f["age_s"] > p.max_age_s or f["dev_sold"]:
            return None
        if entry_ok(f, p):
            entry_at = i - 1
            break
    if entry_at is None:
        return None
    fill_t = trs[entry_at].t + latency_ms
    fi = state_at(trs, fill_t)
    t0 = trs[fi]
    tokens0 = curve.buy_tokens(t0.vsol, t0.vtok, size_sol)
    cost = size_sol + prio_sol
    left, got, took = tokens0, 0.0, False

    def sell(decided: int, amount: float) -> float:
        s = trs[state_at(trs, decided + latency_ms)]
        return curve.sell_sol(s.vsol, s.vtok, amount) - prio_sol

    def close(decided: int, reason: str) -> Dict[str, Any]:
        out = got + sell(decided, left)
        return {"pnl": out / cost - 1.0, "reason": ("take_partial+" + reason) if took else reason,
                "held_s": (decided - fill_t) / 1000.0}

    best, dev = -1.0, False
    last_activity = trs[fi].t
    j = fi + 1
    while True:
        t_idle = last_activity + int(p.idle_exit_s * 1000)
        t_time = fill_t + int((p.runner_time_s if took else p.time_stop_s) * 1000)
        t_gap = min(t_idle, t_time)
        if j >= len(trs) or t_gap < trs[j].t:
            why = "idle" if t_idle <= t_time else ("runner_time" if took else "time_stop")
            return close(max(t_gap, fill_t), why)
        t = trs[j]
        if t.side == "sell" and t.trader == trace.creator:
            dev = True
        pnl = (curve.sell_sol(t.vsol, t.vtok, left) - prio_sol) / (cost * left / tokens0) - 1.0
        best = max(best, pnl)
        reason = exit_reason(pnl, best, (t.t - fill_t) / 1000.0, 0.0, dev, p, took)
        if reason == "take_partial":
            amount = left * p.take_frac
            got += sell(t.t, amount)
            left -= amount
            took = True
        elif reason:
            return close(t.t, reason)
        last_activity = t.t
        j += 1


def state_at(trs: Sequence[Trade], t_ms: int) -> int:
    """Index of the last trade at or before ``t_ms`` (the curve state then)."""
    k = 0
    for i, tr in enumerate(trs):
        if tr.t <= t_ms:
            k = i
        else:
            break
    return k


def score(traces: Sequence[TokenTrace], p: Params, size_sol: float, prio_sol: float,
          latency_ms: int) -> Dict[str, float]:
    res = [r for r in (simulate(t, p, size_sol, prio_sol, latency_ms) for t in traces) if r]
    n = len(res)
    total = sum(r["pnl"] for r in res)
    wins = sum(1 for r in res if r["pnl"] > 0)
    return {"n": n, "mean": total / n if n else 0.0, "total": total,
            "win_rate": wins / n if n else 0.0}


def learn(traces: Sequence[TokenTrace], incumbent: Params, size_sol: float, prio_sol: float,
          latency_ms: int, rng: random.Random, candidates: int = 40,
          min_trades: int = 40, margin: float = 0.02) -> Tuple[Params, Dict[str, Any]]:
    """Evolve the rules on recorded coins: fit on the older 70 %, then the
    winner must beat the incumbent on the newer 30 % it never saw - by
    ``margin`` per trade, on enough trades, while also making money on the
    fit. (The first version promoted on 6 hold-out trades and fitted noise:
    one such promotion lost $244 over the next 117 live trades.)"""
    traces = sorted(traces, key=lambda t: t.created_ms)
    cut = int(len(traces) * 0.7)
    fit, hold = traces[:cut], traces[cut:]
    pool = [incumbent] + [incumbent.mutate(rng, 0.35 if k % 2 else 0.15) for k in range(candidates)]
    pool += [Params().mutate(rng, 0.5) for _ in range(candidates // 4)]
    scored = []
    for p in pool:
        s = score(fit, p, size_sol, prio_sol, latency_ms)
        if s["n"] >= min_trades:
            scored.append((s["mean"] * (s["n"] ** 0.5), p, s))
    scored.sort(key=lambda x: -x[0])
    inc_hold = score(hold, incumbent, size_sol, prio_sol, latency_ms)
    report: Dict[str, Any] = {"traces": len(traces), "incumbent": incumbent.id,
                              "incumbent_hold": inc_hold, "promoted": False}
    bar = inc_hold["mean"] + margin if inc_hold["n"] >= 10 else margin
    for _, p, s in scored[:5]:
        if p.id == incumbent.id or s["mean"] <= 0:
            continue
        h = score(hold, p, size_sol, prio_sol, latency_ms)
        if h["n"] >= max(20, min_trades // 2) and h["mean"] > max(0.0, bar):
            report.update(promoted=True, champion=p.id, fit=s, hold=h, params=p.to_dict())
            return p, report
    return incumbent, report
