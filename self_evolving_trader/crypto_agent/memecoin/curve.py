"""pump.fun bonding-curve math (constant product on virtual reserves).

Prices are SOL per token. ``FEE`` is the total bonding-curve trading fee
(1.25 % per buy and per sell: 0.30 % creator + 0.95 % protocol, per pump.fun's
fee schedule as of 2026). Every simulated fill goes through these functions,
so the paper result already pays the price impact of its own size.
"""
from __future__ import annotations

FEE = 0.0125


def price(vsol: float, vtok: float) -> float:
    return vsol / vtok if vtok > 0 else 0.0


def buy_tokens(vsol: float, vtok: float, sol_in: float, fee: float = FEE) -> float:
    """Tokens received for ``sol_in`` SOL (fee taken from the SOL paid in)."""
    if sol_in <= 0 or vsol <= 0 or vtok <= 0:
        return 0.0
    net = sol_in * (1.0 - fee)
    return vtok - (vsol * vtok) / (vsol + net)


def sell_sol(vsol: float, vtok: float, tokens: float, fee: float = FEE) -> float:
    """SOL received for selling ``tokens`` (fee taken from the SOL paid out)."""
    if tokens <= 0 or vsol <= 0 or vtok <= 0:
        return 0.0
    gross = vsol - (vsol * vtok) / (vtok + tokens)
    return max(0.0, gross * (1.0 - fee))
