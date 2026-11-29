"""Resize a *paper* book as if it had started with a different amount.

    python -m crypto_agent.paper_rescale --data-dir <agent>/data --from 100 --to 1000

Every money amount is multiplied by ``to / from``: cash, holdings, open
position sizes, the equity curve, the risk manager's reference equities, the
dollar P&L and fees of closed trades, and the bust log. Percentages, prices,
decisions, genomes and memories are untouched, so the agent keeps everything it
has learned and its record reads exactly as if it had always traded the bigger
book. Run it with the agent stopped, then set ``start_cash`` to the new amount.

It refuses live brains (a real exchange balance cannot be rescaled) and is
idempotent: it records the size it scaled to and does nothing the second time.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path

DONE_KEY = "paper.rescaled_to"


def _kv(conn, key, default=None):
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _set(conn, key, value) -> None:
    conn.execute("INSERT INTO kv(key, value, updated_at) VALUES(?, ?, ?) ON CONFLICT(key) "
                 "DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                 (key, json.dumps(value), int(time.time() * 1000)))


def rescale(db: Path, old: float, new: float) -> str:
    if old <= 0 or new <= 0:
        raise ValueError("amounts must be positive")
    conn = sqlite3.connect(str(db))
    try:
        if _kv(conn, DONE_KEY) == new:
            return f"already at {new:g}; nothing done"
        if _kv(conn, "broker.live_ledger") is not None:
            raise SystemExit("refusing: this brain has a live ledger")
        f = new / old
        with conn:
            broker = _kv(conn, "broker.state", {}) or {}
            if "cash" in broker:
                broker["cash"] = float(broker["cash"]) * f
            broker["holdings"] = {k: float(v) * f for k, v in (broker.get("holdings") or {}).items()}
            _set(conn, "broker.state", broker)
            book = _kv(conn, "open_positions", {}) or {}
            for p in book.values():
                p["qty"] = float(p["qty"]) * f
                for k in ("margin", "funding"):
                    if k in p and p[k] is not None:
                        p[k] = float(p[k]) * f
            _set(conn, "open_positions", book)
            risk = _kv(conn, "risk.state")
            if risk:
                for k in ("day_start_equity", "peak_equity"):
                    if k in risk:
                        risk[k] = float(risk[k]) * f
                _set(conn, "risk.state", risk)
            log = _kv(conn, "paper.reset_log")
            if log:
                for x in log:
                    if "equity" in x:
                        x["equity"] = float(x["equity"]) * f
                _set(conn, "paper.reset_log", log)
            conn.execute("UPDATE equity SET equity=equity*?, cash=cash*?, exposure=exposure*?", (f, f, f))
            conn.execute("UPDATE trades SET qty=qty*?, pnl=pnl*?, fees=fees*?", (f, f, f))
            conn.execute("INSERT INTO events(ts, level, kind, message, data) VALUES(?,?,?,?,?)",
                         (int(time.time() * 1000), "INFO", "paper_rescale",
                          f"paper book resized from {old:g} to {new:g} (x{f:g})", json.dumps({"factor": f})))
            _set(conn, DONE_KEY, new)
        return f"resized x{f:g} ({old:g} -> {new:g})"
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--from", dest="old", type=float, required=True)
    ap.add_argument("--to", dest="new", type=float, required=True)
    a = ap.parse_args(argv)
    print(rescale(Path(a.data_dir) / "brain1_episodic.sqlite3", a.old, a.new))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
