"""Run the pump.fun paper sniper.

    python -m crypto_agent.memecoin --dir <agent folder>

Reads ``<dir>/config.json`` (``SniperConfig`` fields) and keeps its brain in
``<dir>/data``. By default it decodes pump.fun's own launch and trade events
from a public Solana RPC websocket (``feed: "solana"``, free); ``feed:
"pumpportal"`` uses PumpPortal instead (trade streams there need a funded API
key). Paper only: it never signs or sends a transaction.
Needs ``pip install websockets``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from collections import OrderedDict
from pathlib import Path
from typing import List, Optional

from ..agent import _AgentLock
from ..data.providers import BinancePublicProvider
from .engine import SniperConfig, SniperEngine

URL = "wss://pumpportal.fun/api/data"
log = logging.getLogger("crypto_agent.memecoin")


def now_ms() -> int:
    return int(time.time() * 1000)


async def _sol_price_loop(engine: SniperEngine) -> None:
    binance = BinancePublicProvider(timeout=10, retries=2)
    loop = asyncio.get_running_loop()
    while True:
        try:
            px = await loop.run_in_executor(None, binance.latest_price, "SOL/USDT")
            if px:
                engine.sol_usd = float(px)
        except Exception as exc:
            log.warning("SOL price unavailable: %s", exc)
        await asyncio.sleep(60)


async def _ticker(engine: SniperEngine, ws) -> None:
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(1.0)
        dropped = engine.tick(now_ms())
        if dropped and ws is not None:
            await ws.send(json.dumps({"method": "unsubscribeTokenTrade", "keys": dropped}))
        if time.time() - engine.last_learn >= engine.cfg.learn_every_s:
            try:   # a learner failure must never take the feed (and open positions) down
                report = await loop.run_in_executor(None, engine.maybe_learn, now_ms())
                log.info("learner: %s", {k: report.get(k) for k in ("promoted", "traces", "skipped")}
                         if report else None)
            except Exception:
                log.exception("learner failed; trading continues with the current rules")
                engine.b1.log_event("learner_error", "learner failed; rules unchanged", level="WARNING")


ENV_WS = "JAI_SOLANA_WS"         # full wss URL(s), comma-separated; may embed an API key
ENV_HELIUS = "HELIUS_API_KEY"    # shortcut: the Helius mainnet websocket with this key


def _env(name: str) -> str:
    """An environment variable, also from the Windows user registry when this
    process was started before the variable was set (setx does not reach
    already-running parents such as Explorer-spawned shells)."""
    value = os.environ.get(name, "")
    if value or sys.platform != "win32":
        return value.strip()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return str(winreg.QueryValueEx(k, name)[0]).strip()
    except OSError:
        return ""


def feed_urls(cfg) -> List[str]:
    """Websocket URLs to subscribe on: env override first, then config."""
    raw = _env(ENV_WS)
    if not raw and _env(ENV_HELIUS):
        raw = "wss://mainnet.helius-rpc.com/?api-key=" + _env(ENV_HELIUS)
    urls = [u.strip() for u in (raw or cfg.rpc_ws).split(",") if u.strip()]
    return urls or ["wss://api.mainnet-beta.solana.com"]


def redact(url: str) -> str:
    """Never log a key: drop the query string and any user:pass@."""
    base = url.split("?", 1)[0]
    if "@" in base:
        scheme, rest = base.split("://", 1) if "://" in base else ("", base)
        base = (scheme + "://" if scheme else "") + rest.split("@", 1)[1]
    return base + ("?…" if "?" in url else "")


class Dedupe:
    """Remember recent transaction signatures so parallel feeds count once."""

    def __init__(self, size: int = 50_000) -> None:
        self.size = size
        self.seen: "OrderedDict[str, None]" = OrderedDict()

    def first(self, sig: Optional[str]) -> bool:
        if not sig:
            return True        # cannot tell: let it through
        if sig in self.seen:
            return False
        self.seen[sig] = None
        if len(self.seen) > self.size:
            self.seen.popitem(last=False)
        return True


def handle_raw(engine: SniperEngine, raw, dedupe: Dedupe) -> int:
    """One websocket frame -> engine events; returns how many were new."""
    from .solana_feed import messages_from_notification

    try:
        note = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(note, dict) or note.get("method") != "logsNotification":
        return 0
    value = ((note.get("params") or {}).get("result") or {}).get("value") or {}
    if not dedupe.first(value.get("signature") if isinstance(value, dict) else None):
        return 0
    t = now_ms()
    msgs = messages_from_notification(note)
    for msg in msgs:
        engine.on_event(msg, t)
    return len(msgs)


async def _solana_connection(engine: SniperEngine, websockets, url: str, slot: int,
                             dedupe: Dedupe, delay: float) -> None:
    """One self-healing subscription; several run side by side."""
    from .solana_feed import subscribe_request

    await asyncio.sleep(delay)           # stagger, so they do not drop together
    backoff = 2.0
    while True:
        started = time.time()
        try:
            async with websockets.connect(url, ping_interval=20, max_size=2 ** 23) as ws:
                await ws.send(json.dumps(subscribe_request()))
                async for raw in ws:
                    handle_raw(engine, raw, dedupe)
            backoff = 1.0
        except Exception as exc:
            backoff = next_backoff(backoff, time.time() - started)
            log.warning("feed %d (%s) dropped (%s); reconnecting in %.0fs", slot, redact(url), exc, backoff)
        await asyncio.sleep(backoff)


async def _run_solana(engine: SniperEngine, websockets) -> None:
    urls = feed_urls(engine.cfg)
    n = max(1, int(engine.cfg.feed_connections))
    dedupe = Dedupe()
    engine.b1.log_event("start", f"pump sniper: {n} feed(s) on " + ", ".join(sorted({redact(u) for u in urls}))
                        + f"; rules {engine.params.id}; {len(engine.held)} positions carried over")
    conns = [asyncio.create_task(_solana_connection(engine, websockets, urls[k % len(urls)], k, dedupe, k * 7.0))
             for k in range(n)]
    try:
        await _ticker(engine, None)
    finally:
        for c in conns:
            c.cancel()


async def run(engine: SniperEngine) -> None:
    import websockets  # optional dependency, only this agent needs it

    asyncio.create_task(_sol_price_loop(engine))
    backoff = 2.0
    while True:
        started = time.time()
        try:
            if engine.cfg.feed == "solana":
                await _run_solana(engine, websockets)   # heals itself; only returns on error
                continue
            async with websockets.connect(URL, ping_interval=20, max_size=2 ** 22) as ws:
                await ws.send(json.dumps({"method": "subscribeNewToken"}))
                held = engine.held_mints()
                if held:
                    await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": held}))
                engine.b1.log_event("start", f"pump sniper connected; rules {engine.params.id}; "
                                    f"{len(held)} positions carried over")
                ticker = asyncio.create_task(_ticker(engine, ws))
                backoff = 2.0
                try:
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except ValueError:
                            continue
                        if not isinstance(msg, dict) or "txType" not in msg:
                            continue
                        subs = engine.on_event(msg, now_ms())
                        if subs:
                            await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": subs}))
                finally:
                    ticker.cancel()
        except Exception as exc:
            backoff = next_backoff(backoff, time.time() - started)
            log.warning("feed dropped (%s); reconnecting in %.0fs", exc, backoff)
            engine.b1.log_event("feed_error", f"{exc}", level="WARNING")
            await asyncio.sleep(backoff)


def next_backoff(previous: float, alive_s: float) -> float:
    """Wait before reconnecting. A connection that worked for a while and then
    dropped (the public RPC does this every couple of minutes) reconnects
    almost at once; only quick repeated failures back off, up to a minute.
    Every second waiting is a second of trades the sniper does not see."""
    if alive_s >= 30.0:
        return 1.0
    return min(60.0, max(2.0, previous * 2))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", required=True)
    a = ap.parse_args(argv)
    folder = Path(a.dir).resolve()
    cfg_path = folder / "config.json"
    cfg = SniperConfig.from_dict(json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {})
    data = folder / "data"
    data.mkdir(parents=True, exist_ok=True)
    lock = _AgentLock(data / "agent.lock").acquire()
    engine = SniperEngine(data, cfg)
    try:
        asyncio.run(run(engine))
    except KeyboardInterrupt:
        pass
    finally:
        engine.close()
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
