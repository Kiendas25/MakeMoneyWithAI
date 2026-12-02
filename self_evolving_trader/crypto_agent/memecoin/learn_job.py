"""The pump learner as its own process.

Replaying ~13 000 recorded coins for 40+ candidate rule sets takes minutes of
pure-Python CPU. Run in a thread of the live agent it held the GIL, starved
the asyncio loop, the websocket missed its keep-alive pings and both feeds
dropped - every hour, with positions open. As a separate, low-priority
process it cannot touch the live loop.

    python -m crypto_agent.memecoin.learn_job --lab <pump_lab.sqlite3> --since <ms>
        --params '<json>' --size-sol 0.28 --prio-sol 0.0003 --latency-ms 1500 --seed 1

Prints one JSON object: {"best": {...params}, "report": {...}} or {"skipped": ...}.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import subprocess
import sys
from typing import Any, Dict, List, Optional

from .strategy import Params, TokenTrace, learn


def load(lab: str, since_ms: int) -> List[TokenTrace]:
    conn = sqlite3.connect(f"file:{lab}?mode=ro", uri=True, timeout=30)
    try:
        rows = conn.execute("SELECT data FROM traces WHERE created_ms >= ?", (since_ms,)).fetchall()
    finally:
        conn.close()
    return [TokenTrace.from_json(r[0]) for r in rows]


def run(lab: str, since_ms: int, params: Dict[str, Any], size_sol: float, prio_sol: float,
        latency_ms: int, seed: int, min_traces: int = 200) -> Dict[str, Any]:
    traces = load(lab, since_ms)
    if len(traces) < min_traces:
        return {"skipped": f"only {len(traces)} recorded coins"}
    best, report = learn(traces, Params.from_dict(params), size_sol, prio_sol, latency_ms,
                         random.Random(seed))
    return {"best": best.to_dict(), "report": report}


def run_in_subprocess(lab: str, since_ms: int, params: Dict[str, Any], size_sol: float,
                      prio_sol: float, latency_ms: int, seed: int, timeout_s: float = 1800.0
                      ) -> Dict[str, Any]:
    cmd = [sys.executable, "-m", "crypto_agent.memecoin.learn_job", "--lab", str(lab),
           "--since", str(int(since_ms)), "--params", json.dumps(params), "--size-sol", repr(size_sol),
           "--prio-sol", repr(prio_sol), "--latency-ms", str(int(latency_ms)), "--seed", str(int(seed))]
    kw: Dict[str, Any] = {}
    if os.name == "nt":  # no console window, below-normal priority
        kw["creationflags"] = 0x08000000 | 0x00004000
    pkg_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env = dict(os.environ, PYTHONPATH=pkg_root + os.pathsep + os.environ.get("PYTHONPATH", ""))
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, env=env, **kw)
    if done.returncode != 0:
        raise RuntimeError(f"learn_job failed ({done.returncode}): {done.stderr.strip()[-400:]}")
    lines = [ln for ln in done.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lab", required=True)
    ap.add_argument("--since", type=int, required=True)
    ap.add_argument("--params", required=True)
    ap.add_argument("--size-sol", type=float, required=True)
    ap.add_argument("--prio-sol", type=float, default=0.0003)
    ap.add_argument("--latency-ms", type=int, default=1500)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args(argv)
    if os.name != "nt":
        try:
            os.nice(10)
        except OSError:
            pass
    out = run(a.lab, a.since, json.loads(a.params), a.size_sol, a.prio_sol, a.latency_ms, a.seed)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
