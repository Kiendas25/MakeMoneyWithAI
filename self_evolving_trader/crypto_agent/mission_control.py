"""Mission Control: one live page for every agent in a runs folder.

    python -m crypto_agent.mission_control --runs C:\\path\\to\\jai_runs --open

Each sub-folder of ``--runs`` that holds ``data/brain1_episodic.sqlite3`` is an
agent (``config.json`` beside it says how it is configured). The page polls
``/api/state`` every few seconds and redraws in place, so it is live without
reloading. Brains are opened read-only: the dashboard can never change what an
agent remembers.

The only write it can do is the emergency stop: ``POST /api/kill`` creates the
agent's ``KILL`` file, which makes that agent close everything and stop. It is
accepted only from this machine (Host and Origin must be localhost) and only
with the page's own header, so another website cannot trigger it.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


class _ro:
    """Read-only connection that is really *closed* on exit.

    ``with sqlite3.connect(...)`` only commits or rolls back; it leaves the
    connection - and its Windows file handles - open. Polled every 3 s, that
    kept agents' brains locked against moving or archiving.
    """

    def __init__(self, path: Path) -> None:
        self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        self.conn.row_factory = sqlite3.Row

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, *exc) -> None:
        self.conn.close()


def _kv(conn, key, default=None):
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def _downsample(rows: List[Any], n: int) -> List[Any]:
    if len(rows) <= n:
        return rows
    step = len(rows) / n
    return [rows[int(i * step)] for i in range(n)] + [rows[-1]]


def agent_state(folder: Path, now_ms: Optional[int] = None) -> Dict[str, Any]:
    now_ms = now_ms or int(time.time() * 1000)
    db = folder / "data" / "brain1_episodic.sqlite3"
    cfg: Dict[str, Any] = {}
    if (folder / "config.json").exists():
        cfg = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    out: Dict[str, Any] = {"name": folder.name, "timeframe": cfg.get("timeframe", "?"),
                           "mode": cfg.get("mode", "paper"),
                           "start_cash": float(cfg.get("start_cash", 10_000.0)),
                           "metafilter": bool(cfg.get("metafilter_path")),
                           "radar": bool(cfg.get("radar_enabled")),
                           "killed": (folder / "data" / "KILL").exists()}
    if not db.exists():
        out["status"] = "starting"
        return out
    with _ro(db) as conn:
        eq = conn.execute("SELECT ts, equity, cash, exposure FROM equity ORDER BY ts").fetchall()
        out["equity_curve"] = [[r["ts"], round(r["equity"], 4)] for r in _downsample(eq, 240)]
        out["equity"] = eq[-1]["equity"] if eq else out["start_cash"]
        out["exposure"] = eq[-1]["exposure"] if eq else 0.0
        resets = int(_kv(conn, "paper.resets", 0) or 0)
        out["resets"] = resets
        # Lifetime P&L counts every bust: each reset threw away a whole book.
        lost = sum(out["start_cash"] - float(x.get("equity", 0))
                   for x in (_kv(conn, "paper.reset_log", []) or []))
        out["lifetime_pnl"] = out["equity"] - out["start_cash"] - lost
        t = conn.execute("""SELECT COUNT(*) n, SUM(pnl>0) w, AVG(pnl_pct) a, SUM(pnl) p,
                                   SUM(fees) f FROM trades""").fetchone()
        out["trades"] = int(t["n"] or 0)
        out["win_rate"] = (t["w"] or 0) / t["n"] if t["n"] else None
        out["avg_trade_pct"] = t["a"]
        out["realized_pnl"] = t["p"] or 0.0
        out["fees"] = t["f"] or 0.0
        out["recent_trades"] = [dict(r) for r in conn.execute(
            """SELECT symbol, side, entry_ts, exit_ts, entry_price, exit_price, pnl, pnl_pct,
                      reason_close FROM trades ORDER BY exit_ts DESC LIMIT 8""")]
        positions = _kv(conn, "open_positions", {}) or {}
        out["positions"] = [{"symbol": s, **{k: p.get(k) for k in
                             ("qty", "entry_price", "stop", "take_profit", "entry_ts", "regime", "margin", "leverage", "liq_price", "funding")}}
                            for s, p in positions.items()]
        last = conn.execute("SELECT MAX(ts) t FROM decisions").fetchone()["t"]
        out["last_decision_ts"] = last
        out["recent_decisions"] = [dict(r) for r in conn.execute(
            """SELECT ts, symbol, action, reason FROM decisions
               WHERE action NOT IN ('flat','hold') ORDER BY id DESC LIMIT 8""")]
        mix = conn.execute("""SELECT action, COUNT(*) n FROM decisions
                              WHERE id > (SELECT COALESCE(MAX(id),0) - 2000 FROM decisions)
                              GROUP BY action ORDER BY n DESC""").fetchall()
        out["action_mix"] = {r["action"]: r["n"] for r in mix}
        ev = conn.execute("""SELECT ts, level, kind, message FROM events
                             ORDER BY id DESC LIMIT 12""").fetchall()
        out["events"] = [dict(r) for r in ev]
        out["last_event_ts"] = ev[0]["ts"] if ev else None
        champ = conn.execute("""SELECT id, generation, oos_fitness, genes FROM genomes
                                WHERE status='champion' ORDER BY created_at DESC LIMIT 1""").fetchone()
        if champ:
            out["champion"] = {"id": champ["id"], "generation": champ["generation"],
                               "oos_fitness": champ["oos_fitness"]}
        out["generations"] = conn.execute("SELECT COUNT(*) n FROM generations").fetchone()["n"]
        from .orchestrator import why_not_trading
        out["why_not"] = why_not_trading(conn)[:4]
        risk = _kv(conn, "risk.state", {}) or {}
        out["halted"] = bool(risk.get("halted"))
        out["halt_reason"] = risk.get("halt_reason", "")
        out["agent_heartbeat"] = _kv(conn, "agent.heartbeat")
        radar = _kv(conn, "radar.state")
        if radar:
            out["radar_state"] = {"events": radar.get("events", [])[-20:],
                                  "headlines": sorted(radar.get("headlines", []),
                                                      key=lambda h: -(h.get("seen_at") or 0))[:10]}
    # Decision and equity timestamps are *bar* times (a 1h agent's newest closed
    # bar is 1-2 h old), so they cannot tell alive from dead. The agent writes a
    # wall-clock heartbeat every cycle; events are wall-clock too.
    beat = max(x for x in (out.get("agent_heartbeat"), out.get("last_event_ts"), 0) if x is not None)
    out["heartbeat_ts"] = beat
    out["status"] = "killed" if out["killed"] else ("halted" if out.get("halted") else
                    ("alive" if now_ms - beat < 10 * 60_000 else "silent"))
    return out


def runs_state(root: Path) -> Dict[str, Any]:
    agents = []
    for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_")):
        if (d / "config.json").exists() or (d / "data").exists():
            try:
                agents.append(agent_state(d))
            except sqlite3.Error as exc:  # a busy or half-written brain: show it, don't crash
                agents.append({"name": d.name, "status": "error", "error": str(exc)})
    for a in agents:
        sc = a.get("start_cash") or 0
        a["return_pct"] = ((a.get("lifetime_pnl") or 0) / sc) if sc else 0.0
    return {"generated_at": int(time.time() * 1000), "root": str(root), "agents": agents,
            "orchestrator": orchestrator_state(root), "strategist": strategist_state(root)}


def strategist_state(root: Path) -> Optional[Dict[str, Any]]:
    """The strategist's latest pass, without the per-candidate rows."""
    try:
        r = json.loads((root / "_strategist" / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    agents = {n: {k: v for k, v in a.items() if k != "results"} for n, a in (r.get("agents") or {}).items()}
    return {"generated_at": r.get("generated_at"), "seconds": r.get("seconds"), "agents": agents}


def orchestrator_state(root: Path) -> Optional[Dict[str, Any]]:
    """The orchestrator's latest report, trimmed to what the panel shows."""
    path = root / "_orchestrator" / "report.json"
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    keys = ("generated_at", "totals", "why_losing", "why_winning", "advice", "by_timeframe",
            "gave_back", "winners_capture", "shared", "recent", "evolution", "champions", "by_mode")
    return {k: r.get(k) for k in keys}


def _is_local(value: str) -> bool:
    host = (value or "").split("://")[-1].split("/")[0]
    if host.startswith("["):
        host = host.split("]")[0] + "]"
    else:
        host = host.split(":")[0]
    return host in LOCAL_HOSTS


def make_handler(root: Path):
    page = (Path(__file__).with_name("mission_control.html")).read_text(encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            return _is_local(self.headers.get("Host", ""))

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            path = urlparse(self.path).path
            if path == "/":
                return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/api/state":
                return self._send(200, json.dumps(runs_state(root)).encode(), "application/json")
            return self._send(404, b"not found", "text/plain")

        def do_POST(self):
            path = urlparse(self.path)
            origin = self.headers.get("Origin", "")
            if (not self._host_ok() or (origin and not _is_local(origin))
                    or self.headers.get("X-Mission-Control") != "1"):
                return self._send(403, b"forbidden", "text/plain")
            if path.path != "/api/kill":
                return self._send(404, b"not found", "text/plain")
            name = (parse_qs(path.query).get("agent") or [""])[0]
            target = (root / name).resolve()
            if not name or target.parent != root.resolve() or not target.is_dir():
                return self._send(400, b"unknown agent", "text/plain")
            (target / "data").mkdir(exist_ok=True)
            (target / "data" / "KILL").write_text(f"killed from mission control at {time.ctime()}")
            return self._send(200, b'{"ok":true}', "application/json")

    return Handler


def serve(root: Path, host: str = "127.0.0.1", port: int = 8899, open_browser: bool = False) -> None:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("mission control only binds to this machine")
    server = ThreadingHTTPServer((host, port), make_handler(root))
    url = f"http://{host}:{port}/"
    print(f"mission control on {url} (Ctrl-C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", required=True, help="folder with one sub-folder per agent")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--open", action="store_true")
    a = ap.parse_args(argv)
    serve(Path(a.runs).resolve(), port=a.port, open_browser=a.open)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
