"""The strategist: invents strategies nobody has tried yet and sends the ones
that survive testing to the agent they were tested for.

    python -m crypto_agent.strategist --runs <folder>            # every hour
    python -m crypto_agent.strategist --runs <folder> --once

Each pass, for every exchange agent in the runs folder:

1. **Catalogue what exists**: every genome that agent has ever evaluated
   (its whole ``genomes`` table), every other agent's champion, and every
   candidate this strategist already tested.
2. **Invent**: hundreds of candidates - fresh random rule sets, wild
   cross-breeds of other agents' champions, heavy mutations - drop anything
   too close (normalised gene space) to the catalogue and keep the most
   *novel* of each kind in equal shares. The point is to explore where evolution has not
   looked, not to re-test its neighbourhood.
3. **Test** each on that agent's own markets and settings with the exact
   evaluation the agent's evolution uses (multi-fold walk-forward, the same
   deflation for the number of looks at the data, the same gates: enough
   hold-out trades, drawdown cap, hold-out agrees with the fit).
4. **Deliver** the best few survivors (all gates passed and a positive
   hold-out) as ``immigrants_strategist.json`` in the agent's data folder,
   flagging whether each also beats the champion re-scored on the same candles.
   Below-champion survivors are still worth sending: new, validated genetic
   material for breeding and for the agent's exploration slots. The agent absorbs them into its population; they
   still have to win its own promotion gate (with margin) to ever trade as
   champion.

It never writes into an agent's databases. Report: ``<runs>/_strategist``.
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import Config
from .core.types import Candle
from .evolution.engine import TRIALS_KEY, EvolutionEngine
from .strategy.genome import GENE_SPECS, Genome

log = logging.getLogger("crypto_agent.strategist")

OUT_DIR = "_strategist"
DROP_FILE = "immigrants_strategist.json"
NUMERIC = [k for k, g in GENE_SPECS.items() if g.kind != "bool"]
BOOLS = [k for k, g in GENE_SPECS.items() if g.kind == "bool"]


# ---------------------------------------------------------------- novelty
def gene_vector(genes: Dict[str, Any]) -> List[float]:
    out = []
    for k in NUMERIC:
        spec = GENE_SPECS[k]
        v = float(genes.get(k, spec.default if spec.default is not None else spec.low))
        out.append((v - spec.low) / spec.span())
    out += [1.0 if genes.get(k) else 0.0 for k in BOOLS]
    return out


def distance(a: Sequence[float], b: Sequence[float]) -> float:
    """Mean absolute difference on normalised genes: 0 = identical, 1 = opposite corners."""
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a))


def novelty(v: Sequence[float], known: Sequence[Sequence[float]]) -> float:
    return min((distance(v, k) for k in known), default=1.0)


def invent(rng: random.Random, seeds: Sequence[Genome], n: int, allow_short: bool) -> List[Genome]:
    """Raw candidates: random, cross-bred champions of *other* agents, heavy mutants."""
    out: List[Genome] = []
    for i in range(n):
        r = rng.random()
        if seeds and r < 0.4 and len(seeds) >= 2:
            a, b = rng.sample(list(seeds), 2)
            g, kind = a.crossover(b, rng).mutate(rng, rate=0.6, scale=0.6), "cross"
        elif seeds and r < 0.7:
            g, kind = rng.choice(list(seeds)).mutate(rng, rate=0.9, scale=1.0), "mutant"
        else:
            g, kind = Genome.random(rng), "random"
        genes = Genome.repair(g.genes)
        if not allow_short:
            genes["allow_short"] = False
        out.append(Genome.from_dict(genes, 0, f"strategist:{kind}"))
    return out


# ---------------------------------------------------------------- reading
def _ro(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def exchange_agents(root: Path) -> List[Path]:
    out = []
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith("_"):
            continue
        cfg = d / "config.json"
        if not cfg.exists() or not (d / "data" / "brain1_episodic.sqlite3").exists():
            continue
        try:
            if json.loads(cfg.read_text(encoding="utf-8")).get("kind") == "memecoin":
                continue
        except ValueError:
            continue
        out.append(d)
    return out


def load_config(folder: Path) -> Config:
    return Config.load(str(folder / "config.json"), data_dir=str(folder / "data"))


def read_agent(folder: Path, cfg: Config) -> Dict[str, Any]:
    conn = _ro(folder / "data" / "brain1_episodic.sqlite3")
    try:
        genomes = [(r["id"], json.loads(r["genes"]), r["status"])
                   for r in conn.execute("SELECT id, genes, status FROM genomes")]
        trials = conn.execute("SELECT value FROM kv WHERE key=?", (TRIALS_KEY,)).fetchone()
        history: Dict[str, List[Candle]] = {}
        for sym in cfg.symbol_list:
            rows = conn.execute(
                "SELECT ts, open, high, low, close, volume FROM candles WHERE symbol=? AND timeframe=? "
                "ORDER BY ts DESC LIMIT ?", (sym, cfg.timeframe, cfg.history_bars)).fetchall()
            history[sym] = [Candle(int(r[0]), r[1], r[2], r[3], r[4], r[5]) for r in reversed(rows)]
    finally:
        conn.close()
    champ = next((g for g in genomes if g[2] == "champion"), None)
    return {"genomes": genomes, "champion": champ,
            "trials": int(json.loads(trials[0])) if trials else 0, "history": history}


# ---------------------------------------------------------------- one pass
def run_once(root: Path, candidates: int = 600, test_per_agent: int = 36,
             min_novelty: float = 0.08, seed: Optional[int] = None,
             budget_s: float = 1500.0, max_send: int = 3) -> Dict[str, Any]:
    t0 = time.time()
    rng = random.Random(seed if seed is not None else int(time.time()))
    out = root / OUT_DIR
    out.mkdir(exist_ok=True)
    state_path = out / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    tested: Dict[str, List[str]] = state.setdefault("tested", {})
    sent: Dict[str, List[str]] = state.setdefault("sent", {})
    agents = exchange_agents(root)
    loaded: Dict[str, Tuple[Config, Dict[str, Any]]] = {}
    for d in agents:
        try:
            cfg = load_config(d)
            loaded[d.name] = (cfg, read_agent(d, cfg))
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            log.warning("strategist: cannot read %s: %s", d.name, exc)
    champions = {n: Genome.from_dict(a["champion"][1], 0, f"champion:{n}")
                 for n, (_, a) in loaded.items() if a["champion"]}
    report: Dict[str, Any] = {"generated_at": int(time.time() * 1000), "agents": {}}
    for name, (cfg, info) in loaded.items():
        if time.time() - t0 > budget_s:
            report["agents"][name] = {"skipped": "time budget"}
            continue
        if sum(len(c) for c in info["history"].values()) < 400:
            report["agents"][name] = {"skipped": "not enough stored candles"}
            continue
        seen_ids = {g[0] for g in info["genomes"]} | set(tested.get(name, []))
        known = [gene_vector(g[1]) for g in info["genomes"]]
        known += [gene_vector(c.genes) for c in champions.values()]
        seeds = [c for n, c in champions.items() if n != name]
        pool = [g for g in invent(rng, seeds, candidates, cfg.allow_short) if g.id not in seen_ids]
        scored = sorted(((novelty(gene_vector(g.genes), known), g) for g in pool),
                        key=lambda x: -x[0])
        # equal quota per kind of idea: ranking purely by novelty would only ever
        # pick the random corners of gene space, which almost always lose
        kinds = sorted({g.origin for _, g in scored})
        quota = max(1, test_per_agent // max(1, len(kinds)))
        picks = []
        for kind in kinds:
            picks += [(nv, g) for nv, g in scored if g.origin == kind and nv >= min_novelty][:quota]
        picks = sorted(picks, key=lambda x: -x[0])[:test_per_agent]
        engine = EvolutionEngine(cfg, brain=None, rng=random.Random(rng.random()))  # type: ignore[arg-type]
        # the bar is the champion re-scored *now*, on the same candles and the
        # same deflation - comparing against its score from promotion day would
        # compare two different stretches of market
        bar = None
        if info["champion"]:
            champ = Genome.from_dict(info["champion"][1], 0, "champion")
            bar = engine.evaluate(champ, info["history"], trials=info["trials"]).oos_fitness
        results, passed = [], []
        for nv, g in picks:
            ev = engine.evaluate(g, info["history"], trials=info["trials"])
            ok_gates = (ev.pooled_oos_trades >= cfg.min_trades_for_promotion
                        and ev.worst_oos_drawdown <= cfg.max_drawdown_pct
                        and engine._generalises(ev) and ev.oos_fitness > 0)
            competitive = bar is None or ev.oos_fitness >= bar
            why = ("passou" if ok_gates else
                   "poucos trades" if ev.pooled_oos_trades < cfg.min_trades_for_promotion else
                   "drawdown alto" if ev.worst_oos_drawdown > cfg.max_drawdown_pct else
                   "decorou o passado" if not engine._generalises(ev) else "perde no teste")
            row = {"id": g.id, "why": why, "kind": g.origin.split(":", 1)[-1], "novelty": round(nv, 3), "fitness": round(ev.fitness, 3),
                   "oos": round(ev.oos_fitness, 3), "oos_trades": ev.pooled_oos_trades,
                   "passed": bool(ok_gates), "beats_champion": bool(ok_gates and competitive)}
            results.append(row)
            if row["passed"]:
                passed.append({"from": "strategist", "genome_id": g.id, "genes": g.to_dict(),
                               "oos_fitness": ev.oos_fitness, "novelty": nv,
                               "beats_champion": row["beats_champion"]})
        tested[name] = (tested.get(name, []) + [r["id"] for r in results])[-5000:]
        # the agent only has room for a few newcomers per generation; send the best
        passed = sorted(passed, key=lambda p: -p["oos_fitness"])[:max_send]
        if passed:
            sent[name] = (sent.get(name, []) + [p["genome_id"] for p in passed])[-500:]
            drop = root / name / "data" / DROP_FILE
            try:  # a batch the agent has not absorbed yet is merged, never overwritten
                waiting = json.loads(drop.read_text(encoding="utf-8")) if drop.exists() else []
            except (OSError, ValueError):
                waiting = []
            ids = {p["genome_id"] for p in passed}
            merged = passed + [w for w in waiting if isinstance(w, dict) and w.get("genome_id") not in ids]
            merged = sorted(merged, key=lambda p: -float(p.get("oos_fitness", 0)))[:max_send * 2]
            tmp = drop.with_name(DROP_FILE + ".tmp")
            tmp.write_text(json.dumps(merged, indent=1), encoding="utf-8")
            tmp.replace(drop)
        champ_id = info["champion"][0] if info["champion"] else None
        report["agents"][name] = {
            "sent_total": len(sent.get(name, [])),
            "champion_is_ours": champ_id in set(sent.get(name, [])),
            "catalogue": len(info["genomes"]), "invented": len(pool), "tested": len(results),
            "passed": sum(r["passed"] for r in results),
            "beats_champion": sum(r["beats_champion"] for r in results), "sent": len(passed),
            "champion_bar": None if bar is None else round(bar, 3),
            "reasons": dict(Counter(r["why"] for r in results)),
            "passed_by_kind": dict(Counter(r["kind"] for r in results if r["passed"])),
            "best": max(results, key=lambda r: r["oos"]) if results else None, "results": results}
        log.info("strategist %s: tested %d novel strategies, %d passed", name, len(results), len(passed))
    report["seconds"] = round(time.time() - t0, 1)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(state_path)
    (out / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    (out / "relatorio.md").write_text(render_md(report), encoding="utf-8")
    return report


def render_md(r: Dict[str, Any]) -> str:
    lines = [f"# Estratega - {time.strftime('%Y-%m-%d %H:%M', time.localtime(r['generated_at'] / 1000))}", "",
             "Inventa estratégias que nenhum agente testou, testa-as com as regras de cada agente e "
             "envia as aprovadas como candidatas (o agente ainda decide se a promove).", ""]
    for name, a in r["agents"].items():
        if "skipped" in a:
            lines.append(f"- **{name}**: saltado ({a['skipped']})")
            continue
        best = a["best"]
        lines.append(f"- **{name}**: {a['tested']} novas testadas, **{a['passed']} aprovadas** "
                     f"({a['beats_champion']} melhores que o campeão, {a['sent']} enviadas)"
                     + (f"; melhor nota {best['oos']:+.3f} (campeão {a['champion_bar']})" if best else "")
                     + ("; chumbos: " + ", ".join(f"{k} {v}" for k, v in a["reasons"].items() if k != "passou")
                        if a["reasons"] else "")
                     + ("; **o campeão atual veio do estratega**" if a.get("champion_is_ours") else ""))
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Invent and test strategies no agent has tried.")
    ap.add_argument("--runs", required=True)
    ap.add_argument("--every", type=float, default=3600.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--candidates", type=int, default=600)
    ap.add_argument("--test-per-agent", type=int, default=36)
    a = ap.parse_args(argv)
    root = Path(a.runs).resolve()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not root.is_dir():
        log.error("runs folder %s does not exist", root)
        return 2
    while True:
        try:
            run_once(root, a.candidates, a.test_per_agent)
        except Exception:
            log.exception("strategist pass failed")
            if a.once:
                return 1
        if a.once:
            return 0
        time.sleep(a.every)


if __name__ == "__main__":
    raise SystemExit(main())
