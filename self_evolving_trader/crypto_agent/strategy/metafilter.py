"""Meta-filter: a learned second opinion on every entry.

The genome decides *whether there is a setup*. The meta-filter estimates the
probability that this particular setup ends in a net-of-costs win, from
features that exist at the moment of entry, and vetoes the ones below a
threshold ("meta-labeling", López de Prado). It never opens a trade on its own
and never overrides the risk manager.

Inference is pure Python over a JSON dump of gradient-boosted trees, so the
agent keeps running on the standard library alone. Training happens offline
(see ``research/``) and the model file records the metrics it was validated
with, so the dashboard can show why it is trusted.
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ..core.types import Signal
from .genome import Genome

# Order matters: the model file stores feature names and is checked against it.
# Genome *shape* (stop/target multiples, trailing, time stop) is deliberately
# absent: the live agent trades one champion, so those are constants there, and
# a model allowed to see them learns "which genomes are good" instead of "which
# moments are good". Only features that vary bar to bar are kept.
FEATURES: List[str] = [
    "trend", "macd", "breakout", "meanrev", "rsi", "score", "score_margin",
    "vol", "atr_pct", "trend_strength", "vol_ratio",
    "ret_1", "ret_6", "ret_24", "ret_72", "dist_high_72", "dist_low_72",
    "volume_ratio", "hour_sin", "hour_cos", "dow", "target_vs_cost", "direction",
]


def _ret(closes: Sequence[float], i: int, k: int) -> float:
    j = i - k
    if j < 0 or closes[j] <= 0 or closes[i] <= 0:
        return 0.0
    return math.log(closes[i] / closes[j])


def entry_features(genome: Genome, frame, i: int, signal: Signal,
                   round_trip: float = 0.003) -> Dict[str, float]:
    """Everything here is known at the close of bar ``i`` - nothing later."""
    candles = frame.candles
    c = candles[i]
    closes = [x.close for x in candles[max(0, i - 80): i + 1]]
    k = len(closes) - 1
    g = genome.genes
    f = dict.fromkeys(FEATURES, 0.0)
    for name in ("trend", "macd", "breakout", "meanrev", "rsi", "score", "vol"):
        f[name] = float(signal.features.get(name, 0.0) or 0.0)
    f["score_margin"] = abs(f["score"]) - float(g["entry_threshold"])
    atr = frame.atr[i] or 0.0
    f["atr_pct"] = atr / c.close if c.close > 0 else 0.0
    vol = frame.vol[i] or 0.0
    ref = frame.vol_ref[i] if getattr(frame, "vol_ref", None) is not None else None
    slope = frame.slope[i]
    if vol > 0 and slope is not None:
        f["trend_strength"] = slope * math.sqrt(max(1, getattr(frame, "slope_len", 20))) / vol
    if vol > 0 and ref:
        f["vol_ratio"] = vol / ref
    for kk in (1, 6, 24, 72):
        f[f"ret_{kk}"] = _ret(closes, k, kk)
    window = candles[max(0, i - 71): i + 1]
    hi = max(x.high for x in window)
    lo = min(x.low for x in window)
    if atr > 0:
        f["dist_high_72"] = (hi - c.close) / atr
        f["dist_low_72"] = (c.close - lo) / atr
    vols = [x.volume for x in candles[max(0, i - 24): i]]
    if vols and sum(vols) > 0:
        f["volume_ratio"] = c.volume / (sum(vols) / len(vols))
    t = time.gmtime(c.ts / 1000)
    f["hour_sin"] = math.sin(2 * math.pi * t.tm_hour / 24)
    f["hour_cos"] = math.cos(2 * math.pi * t.tm_hour / 24)
    f["dow"] = float(t.tm_wday)
    if c.close > 0 and round_trip > 0:
        f["target_vs_cost"] = (float(g["tp_atr_mult"]) * atr / c.close) / round_trip
    f["direction"] = float(signal.direction)
    return f


class MetaFilter:
    """Gradient-boosted trees evaluated in pure Python.

    File format (written by ``research/train_metafilter.py``)::

        {"kind": "classifier" | "regression",
         "features": [...], "base_score": float, "threshold": float,
         "trees": [{"f": [...], "t": [...], "l": [...], "r": [...], "v": [...]}],
         "validation": {...}}

    Each tree is flat arrays: node ``n`` splits on feature ``f[n]`` at
    ``t[n]`` (go left if ``x <= t``); a leaf has ``f[n] == -1`` and value
    ``v[n]``. The raw score is ``base_score + sum(leaf values)``: log-odds of a
    win for a classifier, expected net return of the trade for a regression
    model. An entry is allowed when that score clears ``threshold``.
    """

    def __init__(self, spec: Dict[str, Any]) -> None:
        if list(spec["features"]) != FEATURES:
            raise ValueError("model was trained on a different feature set")
        self.spec = spec
        self.kind = spec.get("kind", "classifier")
        self.base = float(spec["base_score"])
        self.threshold = float(spec["threshold"])
        self.trees = spec["trees"]

    @classmethod
    def load(cls, path: "str | Path") -> "MetaFilter":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def maybe_load(cls, path: "str | Path | None") -> Optional["MetaFilter"]:
        if not path:
            return None
        p = Path(path)
        return cls.load(p) if p.exists() else None

    def raw(self, features: Dict[str, float]) -> float:
        x = [float(features.get(name, 0.0)) for name in FEATURES]
        raw = self.base
        for tree in self.trees:
            f, t, left, right, v = tree["f"], tree["t"], tree["l"], tree["r"], tree["v"]
            n = 0
            while f[n] != -1:
                n = left[n] if x[f[n]] <= t[n] else right[n]
            raw += v[n]
        return raw

    def score(self, features: Dict[str, float]) -> float:
        """Probability of a win (classifier) or expected return (regression)."""
        raw = self.raw(features)
        if self.kind == "regression":
            return raw
        return 1.0 / (1.0 + math.exp(-max(-60.0, min(60.0, raw))))

    probability = score  # backwards-compatible name

    def applies(self, features: Dict[str, float]) -> bool:
        """A model trained only on longs has never seen a short: it passes
        shorts through unjudged instead of scoring them out of its depth."""
        if float(features.get("direction", 1.0)) < 0 and not self.spec.get("trained_on_shorts"):
            return False
        return True

    def allows(self, features: Dict[str, float]) -> bool:
        return (not self.applies(features)) or self.score(features) >= self.threshold

    def hook(self, round_trip: float = 0.003):
        """An ``entry_hook`` for ``backtest.simulate``."""
        def _hook(genome, frame, i, signal) -> bool:
            return self.allows(entry_features(genome, frame, i, signal, round_trip))
        return _hook


def from_config(cfg) -> Optional[MetaFilter]:
    """The configured filter, or None. A missing file is an error, not a
    silent "off": a run that was meant to be filtered must not quietly trade
    unfiltered."""
    path = getattr(cfg, "metafilter_path", "") or ""
    if not path:
        return None
    if not Path(path).exists():
        raise FileNotFoundError(f"metafilter_path does not exist: {path}")
    return MetaFilter.load(path)


def hook_from_config(cfg):
    mf = from_config(cfg)
    if mf is None:
        return None
    from . import rules
    return mf.hook(rules.round_trip_cost(cfg.fee_bps, cfg.slippage_bps))
