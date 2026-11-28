"""Turning a genome plus price history into a decision.

One rule engine serves both the backtester and the live loop. The backtester
calls ``signal_at(frame, i)`` walking forward through history; the live agent
calls it with ``i = len(candles) - 1``. There is no second implementation to
drift out of sync, which is the usual way a bot's paper results stop matching
its live ones.

Everything reads only closed candles at or before ``i``: no lookahead.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence

from ..core.types import Candle, Position, Signal
from ..data import indicators as ind
from .genome import Genome

MODULES = ("trend", "macd", "breakout", "meanrev", "rsi")


@dataclass
class Frame:
    """All indicator series a genome needs, computed once over the history."""

    candles: Sequence[Candle]
    ema_fast: ind.Series
    ema_slow: ind.Series
    rsi: ind.Series
    atr: ind.Series
    macd: ind.Series
    donchian: ind.Series
    bb_z: ind.Series
    vol: ind.Series
    slope: ind.Series
    warmup: int
    # Rolling mean of ``vol`` over REGIME_VOL_REF bars: the market's own recent
    # "normal" volatility, so regime bands are relative rather than absolute.
    vol_ref: ind.Series = None  # type: ignore[assignment]
    slope_len: int = 20
    # Smallest move, as a fraction of price, worth opening for. Carried on the
    # frame so the live agent and the backtester cannot drift apart on it.
    min_edge: float = 0.0

    def __len__(self) -> int:
        return len(self.candles)


def round_trip_cost(fee_bps: float, slippage_bps: float) -> float:
    """Fraction of notional a full open-and-close gives away to the venue."""
    return 2.0 * (fee_bps + slippage_bps) / 10_000.0


def min_edge_for(cfg: Any) -> float:
    """The cost floor a setup's target has to clear, from a config.

    Takes the config structurally rather than by import: ``rules`` sits below
    ``config`` and should stay there.
    """
    return float(getattr(cfg, "min_edge_multiple", 0.0)) * round_trip_cost(
        float(getattr(cfg, "fee_bps", 0.0)), float(getattr(cfg, "slippage_bps", 0.0))
    )


# Regime thresholds are dimensionless, so one set works on 5m, 1h, 4h and 1d
# and on BTC as well as on DOGE. Measured on ~3 years of Binance 1h/4h data for
# BTC, SOL and DOGE: |trend strength| has a median of ~0.7 and its 70th
# percentile at ~1.05; the volatility ratio's quartiles sit at ~0.8 and ~1.17.
# The old absolute cut-offs (slope 0.002/bar, vol 0.012/0.035 per bar) were
# daily-bar numbers and labelled 95% of BTC 1h bars 'range_low_vol', which
# made every regime-conditioned gene and lesson a near-constant.
REGIME_VOL_REF = 240
TREND_STRENGTH = 1.0
VOL_HIGH_RATIO = 1.2
VOL_LOW_RATIO = 0.8


def rolling_mean(series: Sequence[Optional[float]], length: int,
                 min_count: int = 50) -> ind.Series:
    """Mean of the last ``length`` non-None values, None until ``min_count``."""
    from collections import deque
    out: ind.Series = [None] * len(series)
    window: deque = deque()
    total = 0.0
    for i, x in enumerate(series):
        if x is None:
            continue
        window.append(x)
        total += x
        if len(window) > length:
            total -= window.popleft()
        if len(window) >= min(length, min_count):
            out[i] = total / len(window)
    return out


def compute_frame(genome: Genome, candles: Sequence[Candle],
                  min_edge: float = 0.0) -> Frame:
    closes = [c.close for c in candles]
    g = genome.genes
    warmup = max(
        int(g["ema_slow"]),
        int(g["rsi_len"]) + 1,
        int(g["atr_len"]) + 1,
        int(g["breakout_len"]),
        int(g["bb_len"]),
        int(g["vol_len"]),
        int(g["slope_len"]),
        35,  # MACD's own seeding
    ) + 1
    vol = ind.realized_vol(closes, int(g["vol_len"]))
    return Frame(
        candles=candles,
        ema_fast=ind.ema(closes, int(g["ema_fast"])),
        ema_slow=ind.ema(closes, int(g["ema_slow"])),
        rsi=ind.rsi(closes, int(g["rsi_len"])),
        atr=ind.atr(candles, int(g["atr_len"])),
        macd=ind.macd_hist(closes),
        donchian=ind.donchian_position(candles, int(g["breakout_len"])),
        bb_z=ind.bollinger_z(closes, int(g["bb_len"])),
        vol=vol,
        slope=ind.slope(closes, int(g["slope_len"])),
        warmup=warmup,
        min_edge=min_edge,
        vol_ref=rolling_mean(vol, REGIME_VOL_REF),
        slope_len=int(g["slope_len"]),
    )


def regime_at(frame: Frame, i: int) -> str:
    """A coarse, human-readable label. Brain 2 groups its lessons by this, so it
    has to be stable and few-valued rather than precise."""
    slope = frame.slope[i]
    vol = frame.vol[i]
    ref = frame.vol_ref[i] if frame.vol_ref is not None else None
    if slope is None or vol is None or not ref or vol <= 0:
        return "unknown"
    # Drift over the slope window measured against the noise over that same
    # window: a t-statistic-like number that means the same thing whatever
    # the bar size.
    strength = slope * math.sqrt(max(1, frame.slope_len)) / vol
    if strength > TREND_STRENGTH:
        trend = "uptrend"
    elif strength < -TREND_STRENGTH:
        trend = "downtrend"
    else:
        trend = "range"
    ratio = vol / ref
    if ratio > VOL_HIGH_RATIO:
        vol_band = "high_vol"
    elif ratio < VOL_LOW_RATIO:
        vol_band = "low_vol"
    else:
        vol_band = "mid_vol"
    return f"{trend}_{vol_band}"


def module_scores(genome: Genome, frame: Frame, i: int) -> Dict[str, float]:
    """Each module votes in [-1, 1]. Positive means "be long"."""
    g = genome.genes
    c = frame.candles[i]
    atr = frame.atr[i] or 0.0
    scores: Dict[str, float] = {m: 0.0 for m in MODULES}

    if frame.ema_fast[i] is not None and frame.ema_slow[i] is not None and atr > 0:
        scores["trend"] = math.tanh((frame.ema_fast[i] - frame.ema_slow[i]) / atr)

    if frame.macd[i] is not None and atr > 0:
        scores["macd"] = math.tanh(frame.macd[i] / atr * 2.0)

    if frame.donchian[i] is not None:
        # Sitting at the top of the range is bullish for a breakout trader.
        scores["breakout"] = ind.clamp(frame.donchian[i])

    if frame.bb_z[i] is not None:
        z = frame.bb_z[i] / max(0.1, float(g["bb_entry_z"]))
        scores["meanrev"] = ind.clamp(-math.tanh(z))  # cheap when stretched low

    if frame.rsi[i] is not None:
        r = frame.rsi[i]
        if r <= g["rsi_buy"]:
            scores["rsi"] = ind.clamp((g["rsi_buy"] - r) / max(1.0, g["rsi_buy"]))
        elif r >= g["rsi_sell"]:
            scores["rsi"] = -ind.clamp((r - g["rsi_sell"]) / max(1.0, 100.0 - g["rsi_sell"]))

    _ = c  # candle kept for future modules; silence linters without hiding intent
    return scores


def blended_score(genome: Genome, scores: Dict[str, float],
                  regime: str = "unknown") -> float:
    """Weighted vote of the modules, with the mix conditioned on the regime.

    Trend and breakout say "this is going somewhere"; in a range they are
    reliably wrong, because the edge of a range is where price turns around
    rather than keeps going. ``range_meanrev_bias`` lets a genome rotate that
    much of its weight to mean-reversion once the regime says range, so one
    genome can hold two behaviours instead of applying its trend logic
    everywhere and paying for it.
    """
    g = genome.genes
    weights = {m: float(g[f"w_{m}"]) for m in MODULES}
    bias = float(g.get("range_meanrev_bias", 0.0))
    if bias > 0 and regime.startswith("range"):
        moved = 0.0
        for name in ("trend", "breakout", "macd"):
            if name in weights:
                shift = weights[name] * bias
                weights[name] -= shift
                moved += shift
        if "meanrev" in weights:
            weights["meanrev"] += moved
    total = sum(weights.values())
    if total <= 0:
        return 0.0
    return ind.clamp(sum(scores[m] * weights[m] for m in MODULES) / total)


def signal_at(genome: Genome, frame: Frame, i: int) -> Signal:
    regime = regime_at(frame, i)
    if i < frame.warmup:
        return Signal(0, 0.0, "warming up", {}, regime)

    scores = module_scores(genome, frame, i)
    score = blended_score(genome, scores, regime)
    g = genome.genes

    vol = frame.vol[i]
    if vol is not None and vol > float(g["max_vol"]):
        return Signal(
            0,
            score,
            f"volatility {vol:.3f} above genome ceiling {g['max_vol']:.3f}",
            {**scores, "vol": vol},
            regime,
        )

    if regime.startswith("range") and not bool(g.get("trade_range", True)):
        return Signal(0, score, f"genome stands aside in {regime}",
                      {**scores, "vol": vol or 0.0}, regime)

    # A setup whose target cannot clear the round trip is a losing lottery
    # ticket however good the signal is: entry and exit each pay a fee and
    # slippage, so a take-profit inside that band loses by construction.
    atr = frame.atr[i]
    close = frame.candles[i].close
    if frame.min_edge > 0 and atr and close > 0:
        target = float(g["tp_atr_mult"]) * atr / close
        if target < frame.min_edge:
            return Signal(
                0,
                score,
                f"target {target * 100:.2f}% below the {frame.min_edge * 100:.2f}% "
                f"cost floor",
                {**scores, "vol": vol or 0.0, "target": target},
                regime,
            )

    threshold = float(g["entry_threshold"])
    direction = 0
    probe = False
    if score >= threshold:
        direction = 1
    elif score <= -threshold and bool(g["allow_short"]):
        direction = -1
    else:
        frac = float(g.get("probe_frac", 1.0))
        if frac < 1.0:
            if score > 0 and score >= threshold * frac:
                direction, probe = 1, True
            elif score < 0 and score <= -threshold * frac and bool(g["allow_short"]):
                direction, probe = -1, True
        if probe and frame.min_edge > 0 and atr and close > 0:
            # The probe's nearer target must still pay for the round trip.
            probe_target = float(g["tp_atr_mult"]) * float(g.get("probe_tp", 1.0)) * atr / close
            if probe_target < frame.min_edge:
                return Signal(
                    0, score,
                    f"probe target {probe_target * 100:.2f}% below the "
                    f"{frame.min_edge * 100:.2f}% cost floor",
                    {**scores, "vol": vol or 0.0, "target": probe_target}, regime)

    lead = max(scores.items(), key=lambda kv: abs(kv[1]))
    side = "long" if direction > 0 else "short" if direction < 0 else "stand aside"
    reason = (
        f"{'probe ' if probe else ''}{side} "
        f"score {score:+.2f} vs {threshold:.2f}, led by {lead[0]} ({lead[1]:+.2f})"
    )
    features = {**scores, "score": score, "vol": vol or 0.0, "atr": frame.atr[i] or 0.0}
    if probe:
        features["probe"] = 1.0
    return Signal(direction, score, reason, features, regime)


def is_probe(signal: Signal) -> bool:
    return bool(signal.features.get("probe")) if signal.features else False


def probe_size_mult(genome: Genome, signal: Signal) -> float:
    return float(genome.genes.get("probe_size", 1.0)) if is_probe(signal) else 1.0


def initial_stops(genome: Genome, frame: Frame, i: int, entry_price: float,
                  direction: int, probe: bool = False) -> tuple[Optional[float], Optional[float]]:
    atr = frame.atr[i]
    if not atr or atr <= 0:
        return None, None
    g = genome.genes
    stop_dist = float(g["stop_atr_mult"]) * atr
    tp_dist = float(g["tp_atr_mult"]) * atr
    if probe:  # low confidence: bank a smaller win sooner
        tp_dist *= float(g.get("probe_tp", 1.0))
    if direction > 0:
        return entry_price - stop_dist, entry_price + tp_dist
    return entry_price + stop_dist, entry_price - tp_dist


def update_trailing_stop(genome: Genome, frame: Frame, i: int, position: Position) -> Optional[float]:
    """Ratchet the stop toward price using bar ``i``'s close; never loosen it.

    The close of bar ``i`` is only known once bar ``i`` has finished
    printing, so the level this returns must not be tested against bar
    ``i`` itself - callers must check ``exit_reason`` against the stop
    already in force *before* calling this, and only store this return
    value for bar ``i + 1`` onward. Testing bar i's low/high against a stop
    this same call just moved is lookahead: it lets the exit see the end of
    the bar before deciding what happened during the bar.
    """
    mult = float(genome.genes["trail_atr_mult"])
    atr = frame.atr[i]
    if mult <= 0 or not atr:
        return position.stop
    close = frame.candles[i].close
    if position.qty > 0:
        candidate = close - mult * atr
        return candidate if position.stop is None else max(position.stop, candidate)
    candidate = close + mult * atr
    return candidate if position.stop is None else min(position.stop, candidate)


def exit_reason(genome: Genome, frame: Frame, i: int, position: Position,
                signal: Signal) -> Optional[str]:
    """Why this position should close now, or ``None`` to hold.

    Checked against the *current* bar's extremes, with the stop taking priority
    over the target when a single bar spans both - the pessimistic assumption,
    because assuming the good fill is how backtests learn to lie.

    ``position.stop`` must be the level that was already in force before bar
    ``i`` opened - i.e. whatever ``update_trailing_stop`` returned for bar
    ``i - 1``, not a ratchet computed from bar ``i``'s own close. Checking a
    bar against a stop derived from that same bar's close is lookahead: the
    stop would be "known" before the bar's low/high happened, when it was
    really only known after.
    """
    candle = frame.candles[i]
    long = position.qty > 0

    if position.stop is not None:
        hit = candle.low <= position.stop if long else candle.high >= position.stop
        if hit:
            # A stop that has ratcheted past the entry is a profit-taking exit,
            # not a loss. Brain 2 groups its lessons by this label, so blurring
            # the two would teach the agent that its stops are too tight when
            # they are in fact working.
            locked_in = position.stop > position.entry_price if long else position.stop < position.entry_price
            return "trailing_stop" if locked_in else "stop_loss"
    if position.take_profit is not None:
        if long and candle.high >= position.take_profit:
            return "take_profit"
        if not long and candle.low <= position.take_profit:
            return "take_profit"
    if position.bars_held >= int(genome.genes["max_bars_held"]):
        return "time_stop"

    exit_threshold = float(genome.genes["exit_threshold"])
    if long and signal.score < -exit_threshold:
        return "signal_flip"
    if not long and signal.score > exit_threshold:
        return "signal_flip"
    return None


def exit_price_for(reason: str, position: Position, candle: Candle) -> float:
    """Where a given exit reason actually fills."""
    if reason in ("stop_loss", "trailing_stop") and position.stop is not None:
        # Gaps fill at the open, not at the stop we hoped for.
        return min(position.stop, candle.open) if position.qty > 0 else max(position.stop, candle.open)
    if reason == "take_profit" and position.take_profit is not None:
        return position.take_profit
    return candle.close


def warmup_bars(genome: Genome) -> int:
    g = genome.genes
    return max(int(g["ema_slow"]), int(g["breakout_len"]), int(g["bb_len"]), 40) + 2
