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
import time
from pathlib import Path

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
            report = await loop.run_in_executor(None, engine.maybe_learn, now_ms())
            log.info("learner: %s", {k: report.get(k) for k in ("promoted", "traces", "skipped")}
                     if report else None)


async def _run_solana(engine: SniperEngine, websockets) -> None:
    from .solana_feed import messages_from_notification, subscribe_request

    async with websockets.connect(engine.cfg.rpc_ws, ping_interval=20, max_size=2 ** 23) as ws:
        await ws.send(json.dumps(subscribe_request()))
        engine.b1.log_event("start", f"pump sniper connected to {engine.cfg.rpc_ws}; "
                            f"rules {engine.params.id}; {len(engine.held)} positions carried over")
        ticker = asyncio.create_task(_ticker(engine, None))
        try:
            async for raw in ws:
                try:
                    note = json.loads(raw)
                except ValueError:
                    continue
                if note.get("method") != "logsNotification":
                    continue
                t = now_ms()
                for msg in messages_from_notification(note):
                    engine.on_event(msg, t)
        finally:
            ticker.cancel()


async def run(engine: SniperEngine) -> None:
    import websockets  # optional dependency, only this agent needs it

    asyncio.create_task(_sol_price_loop(engine))
    backoff = 2.0
    while True:
        started = time.time()
        try:
            if engine.cfg.feed == "solana":
                await _run_solana(engine, websockets)
                await asyncio.sleep(2)   # closed cleanly by the server: reconnect, gently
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
