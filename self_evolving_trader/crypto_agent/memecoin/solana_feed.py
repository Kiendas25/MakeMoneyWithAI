"""pump.fun events straight from a Solana RPC websocket (free, no API key).

PumpPortal's free stream only announces new coins; following their trades
needs a funded API key. The pump.fun program itself emits an Anchor event for
every launch and every trade, and any Solana RPC streams them through
``logsSubscribe``. This module decodes those log lines into the same message
shape PumpPortal uses, so the engine does not care where they came from.

Layouts (little-endian, after the 8-byte Anchor discriminator):
  TradeEvent:  mint[32] sol_amount:u64 token_amount:u64 is_buy:u8 user[32]
               timestamp:i64 virtual_sol_reserves:u64 virtual_token_reserves:u64 ...
  CreateEvent: name:str symbol:str uri:str mint[32] bonding_curve[32] user[32] ...
(str = u32 length + UTF-8 bytes; SOL has 9 decimals, pump tokens 6.)
Later fields that newer program versions append are ignored.
"""
from __future__ import annotations

import base64
import hashlib
import struct
from typing import Any, Dict, Iterable, List, Optional

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
TRADE_DISC = hashlib.sha256(b"event:TradeEvent").digest()[:8]
CREATE_DISC = hashlib.sha256(b"event:CreateEvent").digest()[:8]
INITIAL_VSOL = 30.0
INITIAL_VTOK = 1_073_000_000.0
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(raw: bytes) -> str:
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def subscribe_request(rid: int = 1) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "method": "logsSubscribe",
            "params": [{"mentions": [PUMP_PROGRAM]}, {"commitment": "processed"}]}


def _string(d: bytes, off: int):
    (n,) = struct.unpack_from("<I", d, off)
    if n > 512:
        raise ValueError("string too long")
    return d[off + 4: off + 4 + n].decode("utf-8", "replace"), off + 4 + n


def decode_event(data: bytes) -> Optional[Dict[str, Any]]:
    """One ``Program data:`` payload -> PumpPortal-shaped message, or None."""
    try:
        if data[:8] == TRADE_DISC and len(data) >= 113:
            mint = b58encode(data[8:40])
            sol, tok = struct.unpack_from("<QQ", data, 40)
            is_buy = data[56] == 1
            user = b58encode(data[57:89])
            _ts, vsol, vtok = struct.unpack_from("<qQQ", data, 89)
            if vsol <= 0 or vtok <= 0:
                return None
            return {"txType": "buy" if is_buy else "sell", "mint": mint, "traderPublicKey": user,
                    "solAmount": sol / 1e9, "tokenAmount": tok / 1e6,
                    "vSolInBondingCurve": vsol / 1e9, "vTokensInBondingCurve": vtok / 1e6}
        if data[:8] == CREATE_DISC:
            name, off = _string(data, 8)
            symbol, off = _string(data, off)
            _uri, off = _string(data, off)
            if len(data) < off + 96:
                return None
            mint = b58encode(data[off:off + 32])
            user = b58encode(data[off + 64:off + 96])
            return {"txType": "create", "mint": mint, "traderPublicKey": user, "name": name,
                    "symbol": symbol, "solAmount": 0.0,
                    "vSolInBondingCurve": INITIAL_VSOL, "vTokensInBondingCurve": INITIAL_VTOK}
    except (struct.error, ValueError, IndexError):
        return None
    return None


def messages_from_notification(note: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A ``logsNotification`` -> decoded events (failed transactions skipped)."""
    value = ((note.get("params") or {}).get("result") or {}).get("value") or {}
    if not isinstance(value, dict) or value.get("err") is not None:
        return []
    out = []
    for line in value.get("logs") or []:
        if isinstance(line, str) and line.startswith("Program data: "):
            try:
                ev = decode_event(base64.b64decode(line[14:]))
            except (ValueError, TypeError):
                ev = None
            if ev:
                out.append(ev)
    # A launch and its creator's first buy arrive in one transaction: keep the
    # create first so the coin exists before its first trade.
    out.sort(key=lambda m: 0 if m["txType"] == "create" else 1)
    return out
