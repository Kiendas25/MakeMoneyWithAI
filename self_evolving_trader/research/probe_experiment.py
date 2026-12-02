import sys, random, itertools, json, time
from multiprocessing import Pool
# argv[2]: folder holding load.py (CSV candle loader); the repo root is found from this file
sys.path.insert(0, sys.argv[2] if len(sys.argv) > 2 else "."); sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
from load import load
from crypto_agent.config import Config
from crypto_agent.strategy import backtest
from crypto_agent.strategy.genome import Genome
TF = sys.argv[1]
SYMS = ["BTCUSDT", "ETHUSDT", "XRPUSDT", "BNBUSDT", "SOLUSDT"]
C = {s: load(s, TF) for s in SYMS}
CFG = Config(timeframe=TF)
SPLIT = {s: int(len(C[s]) * 0.7) for s in SYMS}
CTX = backtest.max_context_bars()
PROBES = [(1.0, 0.5, 0.5)] + list(itertools.product([0.5, 0.7], [0.3, 0.5], [0.4, 0.7]))

def run(args):
    genes, probe, period = args
    g = Genome.from_dict(dict(genes, probe_frac=probe[0], probe_size=probe[1], probe_tp=probe[2]))
    tot_ret, trades, wins, pnl_pct = 0.0, 0, 0, []
    for s in SYMS:
        cs = C[s]; k = SPLIT[s]
        if period == "in":
            r = backtest.simulate(g, cs[:k], CFG)
        else:
            r = backtest.simulate(g, cs[k - CTX:], CFG, trade_from=CTX)
        tot_ret += r.metrics.total_return
        trades += r.metrics.trades
        pnl_pct += [t.pnl_pct for t in r.trades]
    return tot_ret / len(SYMS), trades, (sum(p > 0 for p in pnl_pct) / len(pnl_pct)) if pnl_pct else None

if __name__ == "__main__":
    rng = random.Random(7); genomes = []
    for _ in range(160):
        g = Genome.random(rng); g.genes["allow_short"] = False; genomes.append(g.genes)
    t = time.time()
    with Pool(2) as pool:
        base_in = pool.map(run, [(g, PROBES[0], "in") for g in genomes])
        ranked = sorted(range(len(genomes)), key=lambda i: -base_in[i][0])
        top = [i for i in ranked if base_in[i][1] >= 30][:10]
        res = {}
        jobs = [(genomes[i], p, per) for i in top for p in PROBES for per in ("in", "out")]
        out = pool.map(run, jobs)
    k = 0
    rows = []
    for i in top:
        d = {}
        for p in PROBES:
            for per in ("in", "out"):
                d[(p, per)] = out[k]; k += 1
        best_p = max(PROBES[1:], key=lambda p: d[(p, "in")][0])
        rows.append({"base_out": d[(PROBES[0], "out")], "fixed_out": d[((0.7, 0.5, 0.4), "out")],
                     "chosen_out": d[(best_p, "out")], "chosen": best_p,
                     "base_in": d[(PROBES[0], "in")], "chosen_in": d[(best_p, "in")]})
    def agg(key):
        r = [x[key][0] for x in rows]; n = [x[key][1] for x in rows]
        return round(sum(r) / len(r) * 100, 3), sum(n)
    print(TF, f"{time.time()-t:.0f}s  top-10 genomes; mean test return % per market, total test trades")
    for key in ("base_out", "fixed_out", "chosen_out"):
        print(f"  {key:11s}", agg(key))
    better = sum(x["chosen_out"][0] > x["base_out"][0] for x in rows)
    print(f"  in-sample-chosen probes beat no-probes on test in {better}/10 genomes")
    print("  in-sample:", agg("base_in"), "->", agg("chosen_in"))
