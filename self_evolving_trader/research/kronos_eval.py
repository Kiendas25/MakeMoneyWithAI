"""Does Kronos help the agent decide whether to take a trade?

The question is not "does Kronos forecast well" but the one that pays:
*if the agent asked Kronos for a probability before every entry and skipped
the low ones, would it make more money after costs, on data neither of them
has seen?*

1. Random long/short genomes are run through the real backtester on every
   market; each trade gives an entry point and its net result.
2. At each entry, Kronos sees the previous ``--context`` bars (ending at the
   entry bar's close, exactly what the agent knows) and samples ``--paths``
   future paths. From them: P(the trade's side wins), P(it beats the round
   trip), expected move, forecast volatility - for several horizons.
3. Only entries after ``--start`` are used: Kronos was published in Aug 2025,
   so anything earlier may have been in its pre-training corpus.
4. Thresholds are chosen on a calibration window (``--start`` .. ``--split``)
   and judged once on the test window after ``--split``. Simple baselines
   (momentum, recent volatility) go through the identical procedure, so
   Kronos has to beat cheap features, not just zero.

    python research/kronos_eval.py --candles DIR --kronos-dir Kronos --out results
    python research/kronos_eval.py --candles DIR --stub --out /tmp/k   # pipeline check, no torch

Outputs ``points.csv`` (Kronos per entry), ``trades.csv``, ``results.json``
and ``report.md``.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from multiprocessing import Pool
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "research"))

from crypto_agent.config import Config  # noqa: E402
from crypto_agent.core.types import timeframe_ms  # noqa: E402
from crypto_agent.strategy import backtest, rules  # noqa: E402
from crypto_agent.strategy.genome import Genome  # noqa: E402
from metalabel_dataset import load_csv  # noqa: E402

DAY = 86_400_000
_C = {}


# ---------------------------------------------------------------- trades
def _init(candle_dir: str, tf: str) -> None:
    for p in sorted(Path(candle_dir).glob(f"*_{tf}.csv")):
        _C[p.name.split("_")[0]] = load_csv(p)


def _cfg(tf: str, symbol: str = "BTC/USDT") -> Config:
    return Config(timeframe=tf, symbol=symbol, allow_short=True)


def pick_genomes(n: int, seed: int, probe, tf: str) -> list:
    rng = random.Random(seed)
    out, tries = [], 0
    while len(out) < n and tries < n * 50:
        tries += 1
        g = Genome.random(rng)
        g.genes["allow_short"] = 1
        g = Genome.from_dict(g.genes, 0, "kronos-eval")
        if backtest.simulate(g, probe, _cfg(tf)).metrics.trades >= 15:
            out.append(g)
    return out


def run_pair(args):
    genes, gid, symbol, tf, start_ms = args
    g = Genome.from_dict(genes, 0, "kronos-eval")
    res = backtest.simulate(g, _C[symbol], _cfg(tf, symbol))
    tfm = timeframe_ms(tf)
    return [(symbol, gid, t.entry_ts, 1 if t.side == "long" else -1, t.pnl_pct, t.reason_close,
             (t.exit_ts - t.entry_ts) // tfm)
            for t in res.trades if t.entry_ts >= start_ms and t.reason_close != "end_of_data"]


# ---------------------------------------------------------------- Kronos
class KronosPaths:
    """Sample ``paths`` independent futures per point with Kronos.

    ``predict``'s ``sample_count`` averages its paths, which destroys the
    spread a probability needs, so each point is instead repeated ``paths``
    times in one ``predict_batch`` call with ``sample_count=1``.
    """

    def __init__(self, kronos_dir: str, model: str, tokenizer: str, context: int):
        import inspect

        import torch
        sys.path.insert(0, kronos_dir)
        from model import Kronos, KronosPredictor, KronosTokenizer
        dev = "cuda:0" if torch.cuda.is_available() else "cpu"
        tok = KronosTokenizer.from_pretrained(tokenizer)
        mdl = Kronos.from_pretrained(model)
        kw = {"max_context": context}
        if "device" in inspect.signature(KronosPredictor.__init__).parameters:
            kw["device"] = dev
        else:
            tok, mdl = tok.to(dev), mdl.to(dev)
        self.p = KronosPredictor(mdl, tok, **kw)
        self.device = dev
        self.pd = __import__("pandas")

    def sample(self, windows, horizon: int, paths: int, tf_ms: int) -> np.ndarray:
        pd = self.pd
        dfs, xs, ys = [], [], []
        for rows in windows:
            arr = np.asarray(rows, dtype=float)       # ts, o, h, l, c, v
            df = pd.DataFrame({"open": arr[:, 1], "high": arr[:, 2], "low": arr[:, 3],
                               "close": arr[:, 4], "volume": arr[:, 5],
                               "amount": arr[:, 5] * arr[:, 4]})
            x = pd.Series(pd.to_datetime(arr[:, 0].astype("int64"), unit="ms"))
            last = int(arr[-1, 0])
            y = pd.Series(pd.to_datetime([last + k * tf_ms for k in range(1, horizon + 1)], unit="ms"))
            for _ in range(paths):
                dfs.append(df)
                xs.append(x)
                ys.append(y)
        outs = self.p.predict_batch(df_list=dfs, x_timestamp_list=xs, y_timestamp_list=ys,
                                    pred_len=horizon, T=1.0, top_p=0.9, sample_count=1,
                                    verbose=False)
        closes = np.array([o["close"].to_numpy()[:horizon] for o in outs], dtype=float)
        return closes.reshape(len(windows), paths, horizon)


class StubPaths:
    """Random-walk stand-in so the pipeline can be checked without torch."""

    def __init__(self, seed: int = 0):
        self.rng = np.random.default_rng(seed)
        self.device = "stub"

    def sample(self, windows, horizon, paths, tf_ms):
        last = np.array([w[-1][4] for w in windows])[:, None, None]
        steps = self.rng.normal(0, 0.01, (len(windows), paths, horizon)).cumsum(axis=2)
        return last * np.exp(steps)


# ---------------------------------------------------------------- stats
def auc(score, label) -> float:
    score, label = np.asarray(score, float), np.asarray(label, bool)
    pos, neg = label.sum(), (~label).sum()
    if pos == 0 or neg == 0:
        return float("nan")
    order = score.argsort(kind="mergesort")
    ranks = np.empty(len(score))
    s = score[order]
    i = 0
    while i < len(s):                      # average ranks for ties
        j = i
        while j + 1 < len(s) and s[j + 1] == s[i]:
            j += 1
        ranks[order[i:j + 1]] = (i + j) / 2 + 1
        i = j + 1
    return float((ranks[label].sum() - pos * (pos + 1) / 2) / (pos * neg))


def spearman(a, b) -> float:
    a, b = np.asarray(a, float), np.asarray(b, float)
    if len(a) < 3:
        return float("nan")
    ra, rb = a.argsort().argsort(), b.argsort().argsort()
    return float(np.corrcoef(ra, rb)[0, 1])


def block_bootstrap_diff(pnl, keep, day, reps=1000, seed=0):
    """CI of mean(kept) - mean(all), resampling whole days (trades on the
    same day are not independent: many genomes enter on the same move)."""
    rng = np.random.default_rng(seed)
    days = np.unique(day)
    by_day = {d: np.where(day == d)[0] for d in days}
    out = []
    for _ in range(reps):
        idx = np.concatenate([by_day[d] for d in rng.choice(days, len(days))])
        k = keep[idx]
        if k.sum() == 0:
            continue
        out.append(pnl[idx][k].mean() - pnl[idx].mean())
    return [float(np.percentile(out, 2.5)), float(np.percentile(out, 97.5))] if out else [None, None]


# ---------------------------------------------------------------- main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--candles", required=True)
    ap.add_argument("--tf", default="1h")
    ap.add_argument("--genomes", type=int, default=60)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--start", default="2025-09-01")
    ap.add_argument("--split", default="2026-04-01")
    ap.add_argument("--context", type=int, default=400)
    ap.add_argument("--horizon", type=int, default=12)
    ap.add_argument("--horizons", default="1,3,6,12")
    ap.add_argument("--paths", type=int, default=16)
    ap.add_argument("--batch", type=int, default=512, help="series per predict_batch call")
    ap.add_argument("--max-points", type=int, default=12000)
    ap.add_argument("--budget-min", type=float, default=420.0, help="stop sampling after this")
    ap.add_argument("--kronos-dir", default="Kronos")
    ap.add_argument("--model", default="NeoQuasar/Kronos-small")
    ap.add_argument("--tokenizer", default="NeoQuasar/Kronos-Tokenizer-base")
    ap.add_argument("--stub", action="store_true")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    log = lambda m: print(f"[{time.time() - t0:7.0f}s] {m}", flush=True)  # noqa: E731

    import calendar
    to_ms = lambda d: calendar.timegm(time.strptime(d, "%Y-%m-%d")) * 1000  # noqa: E731
    start_ms, split_ms = to_ms(a.start), to_ms(a.split)
    tf_ms = timeframe_ms(a.tf)
    hs = [int(h) for h in a.horizons.split(",") if int(h) <= a.horizon]
    rt = rules.round_trip_cost(Config().fee_bps, Config().slippage_bps)

    # 1. trades -------------------------------------------------------
    _init(a.candles, a.tf)
    probe = _C.get("ETHUSDT") or next(iter(_C.values()))
    genomes = pick_genomes(a.genomes, a.seed, probe[: len(probe) // 2], a.tf)
    log(f"{len(genomes)} trading genomes, {len(_C)} markets")
    jobs = [(g.genes, g.id, s, a.tf, start_ms) for g in genomes for s in sorted(_C)]
    trades = []
    with Pool(a.workers, _init, (a.candles, a.tf)) as pool:
        for rows in pool.imap_unordered(run_pair, jobs, chunksize=2):
            trades.extend(rows)
    log(f"{len(trades)} trades after {a.start}")

    index = {s: {c.ts: i for i, c in enumerate(cs)} for s, cs in _C.items()}
    points = sorted({(s, ts) for s, _, ts, *_ in trades
                     if index[s][ts] >= a.context - 1 and index[s][ts] + a.horizon < len(_C[s])})
    rng = random.Random(a.seed)
    rng.shuffle(points)                     # random order: a budget cut keeps an unbiased subset
    points = points[: a.max_points]
    log(f"{len(points)} unique entry points to forecast")

    # 2. Kronos -------------------------------------------------------
    engine = StubPaths(a.seed) if a.stub else KronosPaths(a.kronos_dir, a.model, a.tokenizer, a.context)
    log(f"forecaster on {engine.device}")
    per_call = max(1, a.batch // a.paths)
    feats = {}
    for b in range(0, len(points), per_call):
        if (time.time() - t0) / 60 > a.budget_min:
            log(f"time budget reached after {len(feats)} points")
            break
        chunk = points[b: b + per_call]
        wins = []
        for s, ts in chunk:
            i = index[s][ts]
            wins.append([c.as_row() for c in _C[s][i - a.context + 1: i + 1]])
        paths = engine.sample(wins, a.horizon, a.paths, tf_ms)          # (n, paths, H)
        for (s, ts), w, pth in zip(chunk, wins, paths):
            i = index[s][ts]
            c0 = w[-1][4]
            closes = np.array([c.close for c in _C[s][i - 24: i + 1]])
            lr = np.diff(np.log(closes))
            f = {"b_vol24": float(lr.std()),
                 "b_ret12": float(c0 / _C[s][i - 12].close - 1)}
            for h in hs:
                r = pth[:, h - 1] / c0 - 1
                f[f"mu{h}"] = float(r.mean())
                f[f"pup{h}"] = float((r > 0).mean())
                f[f"pupc{h}"] = float((r > rt).mean())
                f[f"pdnc{h}"] = float((r < -rt).mean())
                f[f"sd{h}"] = float(r.std())
                f[f"real{h}"] = float(_C[s][i + h].close / c0 - 1)
            feats[(s, ts)] = f
        if (b // per_call) % 10 == 0:
            done = len(feats)
            rate = done / max(1e-9, time.time() - t0)
            log(f"{done}/{len(points)} points ({rate:.2f}/s overall)")
    log(f"forecast {len(feats)} points")

    import csv
    keys = sorted(next(iter(feats.values())).keys()) if feats else []
    with open(out / "points.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["symbol", "ts"] + keys)
        for (s, ts), f in feats.items():
            w.writerow([s, ts] + [f[k] for k in keys])

    # 3. join ---------------------------------------------------------
    rows = []
    for s, gid, ts, side, pnl, reason, bars in trades:
        f = feats.get((s, ts))
        if f is None:
            continue
        r = {"symbol": s, "ts": ts, "side": side, "pnl": pnl, "win": pnl > 0, "bars": bars,
             "test": ts >= split_ms, "day": ts // DAY,
             "b_mom12": side * f["b_ret12"], "b_vol24": f["b_vol24"], "b_lowvol24": -f["b_vol24"]}
        for h in hs:
            r[f"k_p{h}"] = f[f"pup{h}"] if side > 0 else 1 - f[f"pup{h}"]
            r[f"k_pc{h}"] = f[f"pupc{h}"] if side > 0 else f[f"pdnc{h}"]
            r[f"k_mu{h}"] = side * f[f"mu{h}"]
            r[f"k_sd{h}"] = f[f"sd{h}"]
        rows.append(r)
    with open(out / "trades.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["empty"])
        w.writeheader()
        w.writerows(rows)
    log(f"{len(rows)} trades carry a forecast")

    res = evaluate(rows, feats, hs, split_ms, rt, a)
    (out / "results.json").write_text(json.dumps(res, indent=1))
    (out / "report.md").write_text(render(res), encoding="utf-8")
    log("done")
    print(render(res))
    return 0


def evaluate(rows, feats, hs, split_ms, rt, a):
    col = lambda rs, k: np.array([r[k] for r in rs], float)  # noqa: E731
    cal = [r for r in rows if not r["test"]]
    tst = [r for r in rows if r["test"]]
    kfeat = [f"k_{k}{h}" for h in hs for k in ("p", "pc", "mu")]
    bfeat = ["b_mom12", "b_vol24", "b_lowvol24"]
    res = {"config": {k: getattr(a, k) for k in ("tf", "genomes", "start", "split", "context",
                                                   "horizon", "paths", "model", "stub")},
           "round_trip": rt, "n_points": len(feats),
           "n_cal": len(cal), "n_test": len(tst)}
    if len(cal) < 50 or len(tst) < 50:
        res["error"] = "not enough trades in one of the windows"
        return res

    # Forecast skill on the points themselves (no strategy involved).
    pts_test = [(k, f) for k, f in feats.items() if k[1] >= split_ms]
    skill = {}
    for h in hs:
        mu = np.array([f[f"mu{h}"] for _, f in pts_test])
        pup = np.array([f[f"pup{h}"] for _, f in pts_test])
        sd = np.array([f[f"sd{h}"] for _, f in pts_test])
        real = np.array([f[f"real{h}"] for _, f in pts_test])
        vol = np.array([f["b_vol24"] for _, f in pts_test]) * math.sqrt(h)
        nz = real != 0
        skill[h] = {
            "n": int(len(real)),
            "direction_auc": auc(pup[nz], real[nz] > 0),
            "direction_hit": float((np.sign(mu[nz]) == np.sign(real[nz])).mean()),
            "ic": spearman(mu, real),
            "vol_rank_corr_kronos": spearman(sd, np.abs(real)),
            "vol_rank_corr_trailing": spearman(vol, np.abs(real)),
        }
    res["forecast_skill_test"] = skill

    # Does it separate winning trades from losing ones?
    win_t = col(tst, "win").astype(bool)
    pnl_t = col(tst, "pnl")
    res["trade_auc_test"] = {f: auc(col(tst, f), win_t) for f in kfeat + bfeat}
    res["trade_ic_test"] = {f: spearman(col(tst, f), pnl_t) for f in kfeat + bfeat}

    # Filter chosen on calibration, judged once on test.
    def choose(features):
        best = None
        for f in features:
            v = col(cal, f)
            p = col(cal, "pnl")
            for q in np.arange(0.0, 0.71, 0.1):
                thr = float(np.quantile(v, q))
                k = v >= thr
                if k.mean() < 0.3:
                    continue
                m = float(p[k].mean())
                if best is None or m > best[2]:
                    best = (f, thr, m, float(q))
        return best

    day_t = col(tst, "day")
    base = {"n": len(tst), "mean_pct": float(pnl_t.mean() * 100), "win_rate": float(win_t.mean()),
            "sum_pct": float(pnl_t.sum() * 100)}
    res["test_unfiltered"] = base
    for name, feats_ in (("kronos", kfeat), ("baseline", bfeat)):
        f, thr, cal_mean, q = choose(feats_)
        keep = col(tst, f) >= thr
        res[f"filter_{name}"] = {
            "feature": f, "threshold": thr, "cal_drop_share": q, "cal_mean_pct": cal_mean * 100,
            "test_kept": int(keep.sum()), "test_kept_share": float(keep.mean()),
            "test_mean_pct": float(pnl_t[keep].mean() * 100) if keep.any() else None,
            "test_win_rate": float(win_t[keep].mean()) if keep.any() else None,
            "test_gain_vs_all_pct": float((pnl_t[keep].mean() - pnl_t.mean()) * 100) if keep.any() else None,
            "test_gain_ci95_pct": [x * 100 if x is not None else None
                                   for x in block_bootstrap_diff(pnl_t, keep, day_t)],
        }

    # Is "P(win)" a real probability? Reliability on test for the cost-aware one.
    h = max(hs)
    p = col(tst, f"k_pc{h}")
    rel = []
    for lo in np.arange(0, 1.0, 0.1):
        m = (p >= lo) & (p < lo + 0.1 + (1e-9 if lo >= 0.9 else 0))
        if m.sum() >= 20:
            rel.append({"p_bin": f"{lo:.1f}-{lo + 0.1:.1f}", "n": int(m.sum()),
                        "actual_win_rate": float(win_t[m].mean()),
                        "mean_pnl_pct": float(pnl_t[m].mean() * 100)})
    res["reliability_test"] = {"feature": f"k_pc{h}", "bins": rel}
    return res


def render(r) -> str:
    if "error" in r:
        return f"# Kronos eval\n\n{r['error']} (cal {r['n_cal']}, test {r['n_test']})\n"
    L = ["# Kronos: does it help decide entries?", "",
         f"Model {r['config']['model']}{' (STUB)' if r['config']['stub'] else ''}, tf {r['config']['tf']}, "
         f"context {r['config']['context']}, {r['config']['paths']} paths; "
         f"calibration {r['config']['start']}..{r['config']['split']}, test after; "
         f"{r['n_points']} forecasts, {r['n_cal']} cal trades, {r['n_test']} test trades; "
         f"round trip {r['round_trip'] * 100:.2f}%.", "",
         "## Forecast skill (test window, 0.5 = coin flip)", "",
         "| h | n | direction AUC | hit rate | IC | vol rank corr Kronos | vol rank corr trailing |",
         "|---|---|---|---|---|---|---|"]
    for h, s in r["forecast_skill_test"].items():
        L.append(f"| {h} | {s['n']} | {s['direction_auc']:.3f} | {s['direction_hit']:.3f} | {s['ic']:+.3f} "
                 f"| {s['vol_rank_corr_kronos']:+.3f} | {s['vol_rank_corr_trailing']:+.3f} |")
    L += ["", "## Separating winning from losing trades (test AUC)", "",
          "| feature | AUC | IC vs pnl |", "|---|---|---|"]
    for f, v in sorted(r["trade_auc_test"].items(), key=lambda kv: -abs(kv[1] - 0.5)):
        L.append(f"| {f} | {v:.3f} | {r['trade_ic_test'][f]:+.3f} |")
    u = r["test_unfiltered"]
    L += ["", "## The decisive test: filter chosen on calibration, applied once to test", "",
          f"All test trades: {u['n']}, mean {u['mean_pct']:+.3f}%/trade, win rate {u['win_rate']:.1%}.", ""]
    for name in ("kronos", "baseline"):
        f = r[f"filter_{name}"]
        ci = f["test_gain_ci95_pct"]
        L.append(f"- **{name}** `{f['feature']} >= {f['threshold']:.4f}`: keeps {f['test_kept_share']:.0%} "
                 f"({f['test_kept']}), mean {f['test_mean_pct']:+.3f}%/trade, win {f['test_win_rate']:.1%}, "
                 f"gain vs all {f['test_gain_vs_all_pct']:+.3f} pp "
                 f"(95% CI {ci[0]:+.3f} .. {ci[1]:+.3f})")
    L += ["", f"## Is P(win) a real probability? ({r['reliability_test']['feature']})", "",
          "| P bin | n | actual win rate | mean pnl |", "|---|---|---|---|"]
    for b in r["reliability_test"]["bins"]:
        L.append(f"| {b['p_bin']} | {b['n']} | {b['actual_win_rate']:.1%} | {b['mean_pnl_pct']:+.3f}% |")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
