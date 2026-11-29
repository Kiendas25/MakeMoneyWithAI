"""Kronos the way its paper uses it: ranking many assets, not timing one.

The paper's investment test ranks every stock in an index by Kronos'
expected 10-day return and holds the top k (top-k / drop-n, minimum holding,
0.15 % cost per trade). This script reproduces that on any folder of daily
CSVs (``ts,open,high,low,close,volume``, one file per asset) - S&P 500 stocks
or a crypto universe - over a window after Kronos' pre-training data.

Every ``--step`` days (the holding period) it:
  1. forecasts each asset's next ``--horizon`` closes from the last
     ``--context`` daily bars (averaged over ``--samples`` paths);
  2. ranks assets by expected return and updates a top-k book, replacing at
     most ``--dropn`` names per rebalance; costs are charged on turnover;
  3. does the same with two cheap rankers (20-day momentum, 5-day reversal)
     so Kronos has to beat simple ideas, not just zero.

Reported: rank IC per date (mean, t-stat), annualised excess return over the
equal-weight universe, information ratio, t-stat of the per-period excess,
and a block bootstrap CI. Decision rule: Kronos' excess return must be
positive with a 95 % CI above zero AND above both baselines.

    python research/kronos_xsec.py --data DIR --name sp500 --topk 50 --dropn 10 --out OUT
    python research/kronos_xsec.py --data DIR --name crypto --topk 10 --dropn 3 --out OUT --stub
"""
from __future__ import annotations

import argparse
import calendar
import csv
import json
import math
import sys
import time
from pathlib import Path
from typing import Dict, List, Sequence

import numpy as np


def load(folder: Path, min_bars: int) -> Dict[str, np.ndarray]:
    """name -> array (n, 6): ts, open, high, low, close, volume (sorted, deduped)."""
    out = {}
    for p in sorted(folder.glob("*.csv")):
        rows = []
        with open(p, newline="") as fh:
            for r in csv.DictReader(fh):
                try:
                    rows.append([float(r["ts"]), float(r["open"]), float(r["high"]), float(r["low"]),
                                 float(r["close"]), float(r.get("volume") or 0.0)])
                except (KeyError, ValueError):
                    continue
        if len(rows) < min_bars:
            continue
        a = np.array(rows)
        a = a[np.argsort(a[:, 0])]
        a = a[np.concatenate([[True], np.diff(a[:, 0]) > 0])]
        if np.all(a[:, 4] > 0):
            out[p.stem] = a
    return out


def calendar_of(data: Dict[str, np.ndarray]) -> np.ndarray:
    """Trading dates present for most assets (drops holidays/odd stamps)."""
    from collections import Counter
    c = Counter(int(t) for a in data.values() for t in a[:, 0])
    need = 0.5 * len(data)
    return np.array(sorted(t for t, n in c.items() if n >= need), dtype=np.int64)


class KronosRanker:
    def __init__(self, kronos_dir: str, model: str, tokenizer: str, context: int, samples: int, batch: int):
        import inspect

        import pandas as pd
        import torch
        sys.path.insert(0, kronos_dir)
        from model import Kronos, KronosPredictor, KronosTokenizer
        dev = "cuda:0" if torch.cuda.is_available() else "cpu"
        tok, mdl = KronosTokenizer.from_pretrained(tokenizer), Kronos.from_pretrained(model)
        kw = {"max_context": context}
        if "device" in inspect.signature(KronosPredictor.__init__).parameters:
            kw["device"] = dev
        else:
            tok, mdl = tok.to(dev), mdl.to(dev)
        self.p, self.pd, self.samples, self.batch, self.device = KronosPredictor(mdl, tok, **kw), pd, samples, batch, dev

    def expected_returns(self, windows: List[np.ndarray], horizon: int, step_ms: int) -> np.ndarray:
        pd, out = self.pd, []
        for b in range(0, len(windows), self.batch):
            chunk = windows[b: b + self.batch]
            dfs, xs, ys = [], [], []
            for w in chunk:
                dfs.append(pd.DataFrame({"open": w[:, 1], "high": w[:, 2], "low": w[:, 3], "close": w[:, 4],
                                         "volume": w[:, 5], "amount": w[:, 5] * w[:, 4]}))
                xs.append(pd.Series(pd.to_datetime(w[:, 0].astype("int64"), unit="ms")))
                last = int(w[-1, 0])
                ys.append(pd.Series(pd.to_datetime([last + k * step_ms for k in range(1, horizon + 1)], unit="ms")))
            preds = self.p.predict_batch(df_list=dfs, x_timestamp_list=xs, y_timestamp_list=ys,
                                         pred_len=horizon, T=1.0, top_p=0.9,
                                         sample_count=self.samples, verbose=False)
            for w, pr in zip(chunk, preds):
                closes = pr["close"].to_numpy()[:horizon]
                # paper: the signal is the average expected return over the horizon
                out.append(float(np.mean(closes / w[-1, 4] - 1.0)))
        return np.array(out)


class StubRanker:
    """No-skill stand-in (pipeline check without torch)."""
    device = "stub"

    def __init__(self, seed: int = 0):
        self.rng = np.random.default_rng(seed)

    def expected_returns(self, windows, horizon, step_ms):
        return self.rng.normal(0, 0.01, len(windows))


def rank_ic(signal: np.ndarray, realised: np.ndarray) -> float:
    if len(signal) < 5:
        return float("nan")
    rs, rr = signal.argsort().argsort(), realised.argsort().argsort()
    return float(np.corrcoef(rs, rr)[0, 1])


def topk_dropn(held: List[str], ranked: Sequence[str], k: int, n: int) -> List[str]:
    """The paper's rule: keep holdings that still rank well; replace at most n."""
    if not held:
        return list(ranked[:k])
    pos = {s: i for i, s in enumerate(ranked)}
    keep = sorted([s for s in held if s in pos], key=lambda s: pos[s])
    worst = [s for s in reversed(keep) if pos[s] >= k][:n]
    keep = [s for s in keep if s not in worst]
    fresh = [s for s in ranked if s not in keep][: k - len(keep)]
    return keep + fresh


def block_ci(x: np.ndarray, block: int = 4, reps: int = 2000, seed: int = 0):
    rng = np.random.default_rng(seed)
    n = len(x)
    if n < 2 * block:
        return [float("nan"), float("nan")]
    starts = np.arange(n - block + 1)
    means = []
    for _ in range(reps):
        idx = np.concatenate([np.arange(s, s + block) for s in rng.choice(starts, n // block + 1)])[:n]
        means.append(x[idx].mean())
    return [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--start", default="2024-07-01", help="after Kronos' pre-training/validation data")
    ap.add_argument("--context", type=int, default=400)
    ap.add_argument("--horizon", type=int, default=10)
    ap.add_argument("--step", type=int, default=5, help="days between rebalances (= minimum holding)")
    ap.add_argument("--topk", type=int, default=50)
    ap.add_argument("--dropn", type=int, default=10)
    ap.add_argument("--cost", type=float, default=0.0015, help="per side, on traded weight")
    ap.add_argument("--samples", type=int, default=4)
    ap.add_argument("--batch", type=int, default=128)
    ap.add_argument("--periods-per-year", type=float, default=252 / 5)
    ap.add_argument("--kronos-dir", default="Kronos")
    ap.add_argument("--model", default="NeoQuasar/Kronos-small")
    ap.add_argument("--tokenizer", default="NeoQuasar/Kronos-Tokenizer-base")
    ap.add_argument("--budget-min", type=float, default=300.0)
    ap.add_argument("--stub", action="store_true")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    out = Path(a.out) / a.name
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    log = lambda m: print(f"[{time.time() - t0:6.0f}s] {m}", flush=True)  # noqa: E731

    data = load(Path(a.data), a.context + a.horizon + 20)
    cal = calendar_of(data)
    step_ms = int(np.median(np.diff(cal))) if len(cal) > 1 else 86_400_000
    start_ms = calendar.timegm(time.strptime(a.start, "%Y-%m-%d")) * 1000
    dates = [i for i in range(len(cal)) if cal[i] >= start_ms and i + a.step < len(cal)][:: a.step]
    log(f"{a.name}: {len(data)} assets, {len(cal)} dates, {len(dates)} rebalances from {a.start}")
    idx = {s: {int(t): i for i, t in enumerate(arr[:, 0])} for s, arr in data.items()}
    ranker = StubRanker() if a.stub else KronosRanker(a.kronos_dir, a.model, a.tokenizer, a.context,
                                                        a.samples, a.batch)
    log(f"ranker on {ranker.device}")

    books = {"kronos": [], "momentum": [], "reversal": []}
    rets = {k: [] for k in books}
    rets["equal_weight"] = []
    ics = {"kronos": [], "momentum": [], "reversal": []}
    period_dates = []
    for di in dates:
        if (time.time() - t0) / 60 > a.budget_min:
            log("time budget reached")
            break
        t_now, t_next = int(cal[di]), int(cal[di + a.step])
        names, windows, fwd, mom, rev = [], [], [], [], []
        for s, arr in data.items():
            i, j = idx[s].get(t_now), idx[s].get(t_next)
            if i is None or j is None or i < a.context - 1 or i < 21:
                continue
            c = arr[:, 4]
            names.append(s)
            windows.append(arr[i - a.context + 1: i + 1])
            fwd.append(c[j] / c[i] - 1.0)
            mom.append(c[i] / c[i - 20] - 1.0)
            rev.append(-(c[i] / c[i - 5] - 1.0))
        if len(names) < a.topk * 2:
            continue
        fwd = np.array(fwd)
        sig = {"kronos": ranker.expected_returns(windows, a.horizon, step_ms),
               "momentum": np.array(mom), "reversal": np.array(rev)}
        ew = float(fwd.mean())
        rets["equal_weight"].append(ew)
        period_dates.append(t_now)
        fwd_of = dict(zip(names, fwd))
        for k, s_ in sig.items():
            ics[k].append(rank_ic(s_, fwd))
            ranked = [names[i] for i in np.argsort(-s_)]
            new = topk_dropn(books[k], ranked, a.topk, a.dropn)
            turnover = len(set(new) - set(books[k])) / a.topk  # weight bought (= weight sold after the first)
            first = not books[k]
            cost = a.cost * (turnover if first else 2 * turnover)
            books[k] = new
            rets[k].append(float(np.mean([fwd_of[x] for x in new])) - cost)
        if len(period_dates) % 5 == 0:
            log(f"{len(period_dates)} periods; last IC kronos {ics['kronos'][-1]:+.3f}")

    ew = np.array(rets["equal_weight"])
    ppy = a.periods_per_year
    res = {"name": a.name, "assets": len(data), "periods": len(ew), "config": {
        k: getattr(a, k) for k in ("start", "context", "horizon", "step", "topk", "dropn", "cost", "samples",
                                   "model", "stub")},
        "first": time.strftime("%Y-%m-%d", time.gmtime(period_dates[0] / 1000)) if period_dates else None,
        "last": time.strftime("%Y-%m-%d", time.gmtime(period_dates[-1] / 1000)) if period_dates else None,
        "equal_weight_ann": float((np.prod(1 + ew) ** (ppy / max(1, len(ew)))) - 1) if len(ew) else None,
        "rankers": {}}
    for k in ("kronos", "momentum", "reversal"):
        r = np.array(rets[k])
        ex = r - ew
        ic = np.array([x for x in ics[k] if not math.isnan(x)])
        sd = ex.std(ddof=1) if len(ex) > 1 else float("nan")
        res["rankers"][k] = {
            "ann_return": float((np.prod(1 + r) ** (ppy / max(1, len(r)))) - 1) if len(r) else None,
            "excess_per_period_pct": float(ex.mean() * 100) if len(ex) else None,
            "excess_ann_pct": float(ex.mean() * ppy * 100) if len(ex) else None,
            "information_ratio": float(ex.mean() / sd * math.sqrt(ppy)) if sd and sd == sd and sd > 0 else None,
            "excess_t": float(ex.mean() / (sd / math.sqrt(len(ex)))) if sd and sd == sd and sd > 0 else None,
            "excess_ci95_pct": [x * 100 for x in block_ci(ex)],
            "rank_ic_mean": float(ic.mean()) if len(ic) else None,
            "rank_ic_t": float(ic.mean() / (ic.std(ddof=1) / math.sqrt(len(ic)))) if len(ic) > 2 else None,
            "hit_periods": float((ex > 0).mean()) if len(ex) else None,
        }
    kr = res["rankers"]["kronos"]
    best_base = max(res["rankers"]["momentum"]["excess_per_period_pct"] or -1e9,
                    res["rankers"]["reversal"]["excess_per_period_pct"] or -1e9)
    lo = kr["excess_ci95_pct"][0]
    res["passes"] = bool(kr["excess_per_period_pct"] is not None and lo == lo and lo > 0
                         and kr["excess_per_period_pct"] > best_base)
    with open(out / "series.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "equal_weight", "kronos", "momentum", "reversal", "ic_kronos"])
        for i, t in enumerate(period_dates):
            w.writerow([time.strftime("%Y-%m-%d", time.gmtime(t / 1000)), rets["equal_weight"][i],
                        rets["kronos"][i], rets["momentum"][i], rets["reversal"][i], ics["kronos"][i]])
    (out / "results.json").write_text(json.dumps(res, indent=1))
    log(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
