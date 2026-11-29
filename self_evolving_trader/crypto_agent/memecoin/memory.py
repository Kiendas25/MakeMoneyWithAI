"""Brain 2 for the pump.fun sniper: remember every trade, consult them before the next.

Every closed trade becomes a lesson (entry features + net result) in the same
semantic store the exchange agents use (``brain2_semantic.sqlite3``). Before a
new entry the sniper looks up the past trades whose entry looked most alike -
nearest neighbours on the numbers it actually saw (momentum, net SOL in, curve
position, buyers, age) - and:

* vetoes the entry when enough similar trades lost clearly on average;
* trims the size when they lost a little (it never sizes *up*: $20 is the cap).

Hourly it also writes summary lessons (by momentum band and by exit) so the
knowledge it has is readable in plain words.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..brain.cortex import Cortex
from ..core.types import Lesson

FEATURES = ("momentum", "net_sol", "vsol", "buyers", "age_s")


def vector(f: Dict[str, float]) -> Tuple[float, ...]:
    """Features on comparable scales (one unit ~ a meaningful difference)."""
    return (math.log1p(max(-0.9, float(f.get("momentum", 0.0)))) / 0.5,
            float(f.get("net_sol", 0.0)) / 10.0,
            (float(f.get("vsol", 30.0)) - 30.0) / 8.0,
            float(f.get("buyers", 0.0)) / 8.0,
            float(f.get("age_s", 0.0)) / 30.0)


def momentum_band(m: float) -> str:
    return "lento (<100%)" if m < 1.0 else "forte (100-180%)" if m < 1.8 else "explosivo (>180%)"


class PumpMemory:
    def __init__(self, path: Path, k: int = 10, min_neighbours: int = 6,
                 veto_below: float = -0.10) -> None:
        self.cortex = Cortex(path)
        self.k, self.min_neighbours, self.veto_below = k, min_neighbours, veto_below
        self._trades: List[Tuple[Tuple[float, ...], float]] = []
        for r in self.cortex.latest(5000, kind="trade"):
            f = r.meta.get("features")
            if isinstance(f, dict) and "pnl_pct" in r.meta:
                self._trades.append((vector(f), float(r.meta["pnl_pct"])))

    def __len__(self) -> int:
        return len(self._trades)

    # ---------------------------------------------------------------- write
    def add_trade(self, symbol: str, features: Dict[str, float], pnl_pct: float, reason: str,
                  exit_ts: int, held_s: float) -> None:
        f = {k: round(float(features.get(k, 0.0)), 4) for k in FEATURES}
        text = (f"pump {symbol} {exit_ts}: entrou com momentum {f['momentum'] * 100:+.0f}%, "
                f"{f['buyers']:.0f} compradores, {f['net_sol']:+.1f} SOL líquidos, curva {f['vsol']:.0f} SOL, "
                f"{f['age_s']:.0f}s de vida; saiu por {reason} após {held_s:.0f}s com {pnl_pct * 100:+.1f}%")
        self.cortex.remember(Lesson(text=text, kind="trade", weight=1.0,
                                    meta={"features": f, "pnl_pct": pnl_pct, "reason": reason,
                                          "symbol": symbol, "source": "pump"}))
        self._trades.append((vector(f), pnl_pct))

    # ---------------------------------------------------------------- read
    def judge(self, features: Dict[str, float]) -> Tuple[bool, float, str]:
        """(allow, size multiplier <= 1, explanation) for a candidate entry."""
        if len(self._trades) < self.min_neighbours:
            return True, 1.0, f"memória ainda curta ({len(self._trades)} trades)"
        v = vector(features)
        near = sorted(((math.dist(v, tv), pnl) for tv, pnl in self._trades))[: self.k]
        w = [1.0 / (d + 0.25) for d, _ in near]
        mean = sum(wi * p for wi, (_, p) in zip(w, near)) / sum(w)
        wins = sum(1 for _, p in near if p > 0)
        note = f"{len(near)} trades parecidos: média {mean * 100:+.1f}%, {wins} ganhas"
        if mean <= self.veto_below:
            return False, 0.0, note
        if mean < 0:
            return True, max(0.5, 1.0 + 2.0 * mean), note
        return True, 1.0, note

    # ---------------------------------------------------------------- knowledge
    def reflect(self, trades: Sequence[Dict[str, Any]]) -> List[str]:
        """Plain-language summary lessons from all closed trades.

        ``trades``: dicts with ``features`` (entry), ``pnl_pct``, ``pnl``,
        ``reason``. Texts are stable per band/exit, so re-reflecting updates
        the same memories (with fresh numbers in ``meta``) instead of piling up.
        """
        out: List[str] = []
        if not trades:
            return out
        bands: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        exits: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for t in trades:
            bands[momentum_band(float(t["features"].get("momentum", 0.0)))].append(t)
            exits[t["reason"]].append(t)
        lessons = []
        for band, rows in sorted(bands.items()):
            n, wins = len(rows), sum(1 for r in rows if r["pnl"] > 0)
            usd = sum(r["pnl"] for r in rows)
            text = f"pump: entradas com momentum {band}"
            lessons.append(Lesson(text=text, kind="reflection", weight=1.0, meta={
                "n": n, "wins": wins, "usd": round(usd, 2),
                "avg_pct": round(sum(r["pnl_pct"] for r in rows) / n, 4), "source": "pump"}))
            out.append(f"{text}: {n} trades, {wins} ganhas, {usd:+.2f} USD")
        for reason, rows in sorted(exits.items()):
            n, usd = len(rows), sum(r["pnl"] for r in rows)
            text = f"pump: trades que saíram por {reason}"
            lessons.append(Lesson(text=text, kind="reflection", weight=1.0, meta={
                "n": n, "usd": round(usd, 2),
                "avg_pct": round(sum(r["pnl_pct"] for r in rows) / n, 4), "source": "pump"}))
            out.append(f"{text}: {n}, {usd:+.2f} USD")
        stops = [r["pnl_pct"] for r in exits.get("stop_loss", [])]
        if stops:
            text = "pump: o stop não protege nas quedas rápidas"
            lessons.append(Lesson(text=text, kind="reflection", weight=1.0, meta={
                "n": len(stops), "avg_stop_fill_pct": round(sum(stops) / len(stops), 4),
                "worst_pct": round(min(stops), 4), "source": "pump"}))
            out.append(f"{text}: stops executados em média a {sum(stops) / len(stops) * 100:+.1f}% "
                       f"(pior {min(stops) * 100:+.1f}%)")
        for lesson in lessons:
            self.cortex.remember(lesson)
        return out

    def close(self) -> None:
        self.cortex.close()
