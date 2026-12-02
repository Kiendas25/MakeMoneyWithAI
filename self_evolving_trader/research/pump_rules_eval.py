"""Replay candidate pump-sniper rules on the coins the live agent recorded.

    python research/pump_rules_eval.py <agent data dir> [--sol-usd 70] [--hours 24]

Read-only. Splits the recorded coins in time (older 70 % / newer 30 %), scores
each rule set on both halves with the same replay the learner uses (curve
math, 1.25 % fee per side, priority fee, 1.5 s latency), and runs the learner
itself once to show what it would promote. Prints mean % per trade, trade
count and win rate; a rule set is only interesting if it holds up on the
newer part it was not chosen on.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import random
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crypto_agent.memecoin.strategy import Params, TokenTrace, learn, score  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--sol-usd", type=float, default=70.0)
    ap.add_argument("--trade-usd", type=float, default=20.0)
    ap.add_argument("--hours", type=float, default=24.0)
    a = ap.parse_args()
    data = Path(a.data)
    lab = sqlite3.connect(f"file:{data / 'pump_lab.sqlite3'}?mode=ro", uri=True)
    since = int(time.time() * 1000 - a.hours * 3_600_000)
    traces = sorted((TokenTrace.from_json(r[0]) for r in
                     lab.execute("SELECT data FROM traces WHERE created_ms>=?", (since,))),
                    key=lambda t: t.created_ms)
    lab.close()
    b1 = sqlite3.connect(f"file:{data / 'brain1_episodic.sqlite3'}?mode=ro", uri=True)
    row = b1.execute("SELECT value FROM kv WHERE key='pump.params'").fetchone()
    b1.close()
    live = Params.from_dict(json.loads(row[0]) if row else {})
    size = a.trade_usd / a.sol_usd - 0.0003
    cut = int(len(traces) * 0.7)
    fit, hold = traces[:cut], traces[cut:]
    print(f"{len(traces)} coins ({len(fit)} older / {len(hold)} newer); live rules {live.id}")

    def show(name, p):
        f = score(fit, p, size, 0.0003, 1500)
        h = score(hold, p, size, 0.0003, 1500)
        print(f"  {name:38} older {f['n']:4}t {f['mean']*100:+6.1f}%/t win {f['win_rate']*100:3.0f}% | "
              f"newer {h['n']:4}t {h['mean']*100:+6.1f}%/t win {h['win_rate']*100:3.0f}%")
        return f, h

    r = dataclasses.replace
    show("live rules", live)
    show("first rules (defaults)", Params())
    for mm in (0.5, 1.0, 1.5, 2.5):
        show(f"live + max_momentum {mm}", r(live, max_momentum=mm))
    for tf, rd in ((0.5, 0.3), (0.5, 0.5), (0.7, 0.4)):
        show(f"live + take {tf:.0%} then runner -{rd:.0%}", r(live, take_frac=tf, runner_drop=rd))
    for tp in (0.3, 0.5):
        show(f"live tp {tp:.0%} + take 50% runner -40%", r(live, take_profit=tp, take_frac=0.5, runner_drop=0.4))
    show("live + mm 1.0 + take 50% runner -40%", r(live, max_momentum=1.0, take_frac=0.5, runner_drop=0.4))
    show("live + stop 25% (latency-realistic)", r(live, stop_loss=0.25))
    t0 = time.time()
    best, rep = learn(traces, live, size, 0.0003, 1500, random.Random(7), candidates=40)
    print(f"\nlearner ({time.time() - t0:.0f}s): promoted={rep['promoted']} "
          f"incumbent hold-out {rep['incumbent_hold']['n']}t {rep['incumbent_hold']['mean']*100:+.1f}%/t")
    if rep["promoted"]:
        print(f"  -> {best.id}: hold-out {rep['hold']['n']}t {rep['hold']['mean']*100:+.1f}%/t; "
              + json.dumps({k: round(v, 3) for k, v in best.to_dict().items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
