"""Build the meta-filter training set from the backtester.

For every (genome, market) pair, simulate the whole history and record, for
each trade, the features known at its entry and whether it ended net-positive.
Genomes are random but filtered to ones that actually trade, and they are
split into two disjoint pools so the filter is tested on genomes it never saw.

    python research/metalabel_dataset.py --candles DIR --tf 1h --out data.csv

CSV candle files are named <SYMBOL>_<tf>.csv with ts,open,high,low,close,volume.
"""
from __future__ import annotations

import argparse
import csv
import random
import sys
import time
from multiprocessing import Pool
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crypto_agent.config import Config  # noqa: E402
from crypto_agent.core.types import Candle  # noqa: E402
from crypto_agent.strategy import backtest, rules  # noqa: E402
from crypto_agent.strategy.genome import Genome  # noqa: E402
from crypto_agent.strategy.metafilter import FEATURES, entry_features  # noqa: E402

_CANDLES = {}


def load_csv(path: Path):
    with open(path) as fh:
        r = csv.reader(fh)
        next(r)
        return [Candle.from_row(row) for row in r]


def _init(candle_dir: str, tf: str):
    for p in sorted(Path(candle_dir).glob(f"*_{tf}.csv")):
        _CANDLES[p.name.split("_")[0]] = load_csv(p)


def pick_genomes(n: int, seed: int, probe, cfg) -> list:
    """Random genomes that actually trade on a probe market."""
    rng = random.Random(seed)
    out = []
    tries = 0
    while len(out) < n and tries < n * 40:
        tries += 1
        g = Genome.random(rng)
        g.genes["allow_short"] = False
        r = backtest.simulate(g, probe, cfg)
        if r.metrics.trades >= 15:
            out.append(g)
    return out


def run_pair(args):
    gdict, gid, pool_name, symbol, tf = args
    cfg = Config(timeframe=tf, symbol=symbol)
    genome = Genome.from_dict(gdict, 0, "dataset")
    candles = _CANDLES[symbol]
    rt = rules.round_trip_cost(cfg.fee_bps, cfg.slippage_bps)
    feats = {}

    def hook(g, frame, i, signal):
        feats[frame.candles[i].ts] = entry_features(g, frame, i, signal, rt)
        return True

    res = backtest.simulate(genome, candles, cfg, entry_hook=hook)
    rows = []
    for t in res.trades:
        f = feats.get(t.entry_ts)
        if f is None or t.reason_close == "end_of_data":
            continue
        rows.append([symbol, gid, pool_name, t.entry_ts, t.reason_close,
                     round(t.pnl_pct, 6), int(t.pnl > 0)] + [round(f[k], 6) for k in FEATURES])
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--candles", required=True)
    ap.add_argument("--tf", default="1h")
    ap.add_argument("--genomes", type=int, default=120)
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    _init(a.candles, a.tf)
    cfg = Config(timeframe=a.tf)
    probe = _CANDLES["ETHUSDT"]
    t0 = time.time()
    genomes = pick_genomes(a.genomes, a.seed, probe[: len(probe) // 2], cfg)
    print(f"{len(genomes)} trading genomes in {time.time() - t0:.0f}s", flush=True)
    jobs = []
    for k, g in enumerate(genomes):
        pool_name = "A" if k % 3 else "B"   # 2/3 train genomes, 1/3 held-out genomes
        for sym in sorted(_CANDLES):
            jobs.append((g.genes, g.id, pool_name, sym, a.tf))
    n = 0
    with open(a.out, "w", newline="") as fh, Pool(a.workers, _init, (a.candles, a.tf)) as pool:
        w = csv.writer(fh)
        w.writerow(["symbol", "genome", "pool", "entry_ts", "reason_close", "pnl_pct", "win"]
                   + FEATURES)
        for rows in pool.imap_unordered(run_pair, jobs, chunksize=4):
            w.writerows(rows)
            n += len(rows)
    print(f"{n} trades from {len(jobs)} runs in {time.time() - t0:.0f}s -> {a.out}", flush=True)


if __name__ == "__main__":
    main()
